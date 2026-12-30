import json
import socket
import struct
import threading
import unittest
from unittest.mock import Mock, patch

import quest_audio_receiver as wire
from audio_route import RouteError
from quest_audio_live_lab import LiveLoopbackLab, main
from live_51_sink import LiveAc3Sink
from test_quest_audio_receiver import CFG, frame, pack


class LiveLabTests(unittest.TestCase):
    timing = dict(route_epoch=1, generation=1, pts=0, dts=wire.UNKNOWN_TS,
                  time_base_num=1, time_base_den=90000)
    def test_epoch_bound_output_rejects_byte_only_sink_before_start(self):
        from quest_audio_lab import SilentCapture
        from quest_audio_live_lab import _CommittedOutput

        sink = Mock(spec=['start', 'write', 'close'])
        capture = SilentCapture()
        output = _CommittedOutput(capture, 'fixture', 0, Mock(return_value=sink), route_epoch=1)
        try:
            with self.assertRaisesRegex(RuntimeError, 'requires a timed sink'):
                output.write_packet(frame(), **self.timing)
            sink.start.assert_not_called()
            sink.write.assert_not_called()
            self.assertEqual(capture.summary()['packets'], 0)
        finally:
            output.close()
        sink.close.assert_called_once_with()

    def test_wrong_first_timed_epoch_does_not_construct_output(self):
        from quest_audio_lab import SilentCapture
        from quest_audio_live_lab import _CommittedOutput

        factory = Mock()
        capture = SilentCapture()
        output = _CommittedOutput(capture, 'fixture', 0, factory, route_epoch=1)
        self.addCleanup(output.close)
        with self.assertRaisesRegex(RuntimeError, 'requires timed packets'):
            output.write(frame())
        for metadata in ({}, {'route_epoch': True}, {'route_epoch': 2}):
            with self.subTest(metadata=metadata):
                with self.assertRaisesRegex(RuntimeError, 'epoch mismatch'):
                    output.write_packet(frame(), **metadata)
        factory.assert_not_called()
        self.assertEqual(capture.summary()['packets'], 0)
        for invalid in ({'generation': True}, {'pts': wire.UNKNOWN_TS}, {'time_base_den': 0}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'timing metadata'):
                output.write_packet(frame(), **(self.timing | invalid))
        factory.assert_not_called()
        output.write_packet(frame(), **self.timing)
        factory.return_value.start.assert_called_once_with()
        factory.return_value.write_packet.assert_called_once_with(frame(), **self.timing)
        with self.assertRaisesRegex(RuntimeError, 'requires timed packets'):
            output.write(frame())
        factory.return_value.write.assert_not_called()
        self.assertEqual(capture.summary()['packets'], 1)

    def test_revocation_during_sink_construction_prevents_start_and_write(self):
        import threading
        from quest_audio_lab import SilentCapture
        from quest_audio_live_lab import _CommittedOutput

        cancel = threading.Event()
        sink = Mock()

        def construct(*args, **kwargs):
            cancel.set()
            return sink

        capture = SilentCapture()
        output = _CommittedOutput(capture, 'fixture', 0, construct, route_cancel=cancel)
        try:
            with self.assertRaisesRegex(RuntimeError, 'route cancelled'):
                output.write(frame())
            sink.start.assert_not_called()
            sink.write.assert_not_called()
            self.assertEqual(capture.summary()['packets'], 0)
        finally:
            output.close()
        sink.close.assert_called_once_with()

    def test_async_underflow_revokes_stalled_live_route(self):
        created = []
        written = threading.Event()
        class Sink(LiveAc3Sink):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)
            def start(self):
                self.started = True
            def write(self, data):
                written.set()
            def write_packet(self, data, **metadata):
                self.write(data)

        with LiveLoopbackLab('device', 'session', endpoint='endpoint', device_index=1,
                             confirm_audible=True, enabled=True, sink_factory=Sink) as lab:
            epoch, token, port = lab.start()
            with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
                client.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=token)).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(wire.record(client)[0], 5)
                lab.acknowledge_muted(epoch, 'device', 'session')
                lab.commit()
                client.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                self.assertTrue(written.wait(2))
                # Keep the sender open and send nothing more.
                out = bytearray(24)
                created[0]._callback(out, 1, None, Mock(output_underflow=True))
                lab.worker.join(2)
                self.assertFalse(lab.worker.is_alive(), 'stalled receiver was not interrupted')
                self.assertEqual(lab.control.snapshot()['owner'], 'none')
                self.assertTrue(created[0].closed)
                self.assertEqual(out, bytes(24))

    def test_cli_requires_explicit_consent_before_runner(self):
        with patch('quest_audio_live_lab.quest_audio_lab_runner.main') as runner:
            with self.assertRaises(SystemExit):
                main(['--endpoint', 'endpoint', '--device-index', '1'])
            runner.assert_not_called()

    def test_commit_gates_live_sink_and_close_aborts(self):
        created = []
        written = threading.Event()
        precommit_processed = threading.Event()
        original_record = wire.record
        reads = 0
        def observed_record(*args, **kwargs):
            nonlocal reads
            reads += 1
            # Config, reset and the pre-commit packet have been processed when
            # the receiver asks for its fourth record.
            if reads == 4:
                precommit_processed.set()
            return original_record(*args, **kwargs)
        class Sink:
            def __init__(self, endpoint, index, confirm_audible, failure_event):
                self.args = endpoint, index, confirm_audible
                self.started = self.closed = False
                self.frames = []
                created.append(self)
            def start(self):
                self.started = True
            def write(self, data):
                self.frames.append(data)
                written.set()
            def close(self):
                self.closed = True

        with self.assertRaises(ValueError):
            LiveLoopbackLab('device', 'session', endpoint='endpoint', device_index=1,
                            enabled=True, sink_factory=Sink)
        with patch.object(wire, 'record', side_effect=observed_record), \
             LiveLoopbackLab('device', 'session', endpoint='endpoint', device_index=1,
                             confirm_audible=True, enabled=True, sink_factory=Sink) as lab:
            epoch, token, port = lab.start()
            with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
                client.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=token)).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(original_record(client)[0], 5)
                client.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                self.assertTrue(precommit_processed.wait(2))
                with self.assertRaises(RouteError):
                    lab.commit()
                self.assertEqual(created, [])
                lab.acknowledge_muted(epoch, 'device', 'session')
                lab.commit()
                client.sendall(pack(2, struct.pack('>Qqq', 1, 1, 1) + frame()))
                self.assertTrue(written.wait(2))
                self.assertEqual(created[0].args, ('endpoint', 1, True))
                self.assertTrue(created[0].started)
                self.assertEqual(created[0].frames, [frame()])
        self.assertTrue(created[0].closed)
        self.assertTrue(lab.capture.closed)
        self.assertEqual(lab.control.snapshot()['owner'], 'none')

    def test_start_failure_closes_sink(self):
        sink = Mock()
        sink.start.side_effect = RuntimeError('startup failure')
        with LiveLoopbackLab('device', 'session', endpoint='endpoint', device_index=1,
                             confirm_audible=True, enabled=True,
                             sink_factory=Mock(return_value=sink)) as lab:
            epoch, token, port = lab.start()
            with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
                client.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=token)).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(wire.record(client)[0], 5)
                lab.acknowledge_muted(epoch, 'device', 'session')
                lab.commit()
                client.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
                lab.worker.join(2)
                self.assertFalse(lab.worker.is_alive())
        sink.close.assert_called_once()

    def test_explicit_eos_forwards_route_cancel_to_live_sink_before_close(self):
        sink = Mock()
        with LiveLoopbackLab('device', 'session', endpoint='endpoint', device_index=1,
                             confirm_audible=True, enabled=True,
                             sink_factory=Mock(return_value=sink)) as lab:
            epoch, token, port = lab.start()
            with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
                client.sendall(wire.MAGIC + pack(1, json.dumps(dict(CFG, token=token)).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(wire.record(client)[0], 5)
                lab.acknowledge_muted(epoch, 'device', 'session')
                lab.commit()
                client.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()) + pack(4))
                lab.worker.join(2)
                self.assertFalse(lab.worker.is_alive())
        sink.drain_with_cancel.assert_called_once_with(lab.receiver.cancel)
        sink.drain.assert_not_called()
        sink.close.assert_called_once_with()
        self.assertEqual(lab.control.snapshot()['owner'], 'none')

    def test_committed_timed_sink_receives_tqa2_pts_and_local_route_epoch(self):
        created = []
        written = threading.Event()

        class TimedSink:
            def __init__(self, endpoint, index, confirm_audible, failure_event):
                self.args = endpoint, index, confirm_audible
                self.timed_packets = []
                self.closed = False
                created.append(self)

            def start(self):
                pass

            def write(self, data):
                raise AssertionError('timed sink must receive packet metadata')

            def write_packet(self, data, **metadata):
                self.timed_packets.append((data, metadata))
                written.set()

            def close(self):
                self.closed = True

        with LiveLoopbackLab('device', 'session', endpoint='endpoint', device_index=1,
                             confirm_audible=True, enabled=True,
                             sink_factory=TimedSink) as lab:
            epoch, token, port = lab.start()
            stream_config = dict(CFG, time_base_num=1001, time_base_den=90_000)
            pts, dts = 91_091, wire.UNKNOWN_TS
            with socket.create_connection(('127.0.0.1', port), timeout=2) as client:
                client.sendall(wire.MAGIC + pack(1, json.dumps(dict(stream_config, token=token)).encode()) +
                               pack(3, struct.pack('>Q', 1)))
                self.assertEqual(wire.record(client)[0], 5)
                lab.acknowledge_muted(epoch, 'device', 'session')
                lab.commit()
                client.sendall(pack(2, struct.pack('>Qqq', 1, pts, dts) + frame()))
                self.assertTrue(written.wait(2))

        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)
        self.assertEqual(created[0].timed_packets, [(frame(), {
            'route_epoch': epoch,
            'generation': 1,
            'pts': pts,
            'dts': dts,
            'time_base_num': 1001,
            'time_base_den': 90_000,
        })])


if __name__ == '__main__':
    unittest.main()