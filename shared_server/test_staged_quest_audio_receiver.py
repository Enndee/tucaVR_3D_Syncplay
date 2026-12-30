import json
import socket
import struct
import threading
import unittest
from unittest.mock import patch

import quest_audio_receiver as r
from test_quest_audio_receiver import TOKEN, CFG, Sink, frame, pack


class StagedReceiverTests(unittest.TestCase):
    def test_sink_failure_event_preserves_safe_ticketed_detail(self):
        notified = threading.Event()
        failures = []

        class DecoderFailureSink(Sink):
            def __init__(self):
                super().__init__()
                self.failure_event = threading.Event()
                self.failure_detail = 'decoder_worker_failed'

        sink = DecoderFailureSink()
        receiver = r.StagedReceiver(
            TOKEN, lambda: sink,
            lambda epoch: (failures.append(epoch), notified.set()),
            test_only=True, drain_on_eos=True)
        receiver.prepare(40)
        left, right = socket.socketpair()
        errors = []

        def run():
            try:
                receiver.receive(40, right)
            except Exception as exc:
                errors.append(exc)

        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(40, 2))
            sink.failure_event.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertTrue(notified.wait(2))
        self.assertEqual(failures, [40])
        self.assertEqual(errors, [])
        self.assertEqual(receiver.failure_reason, 'decoder_worker_failed')
        self.assertEqual(receiver.state, 'failed')
        self.assertTrue(sink.closed)

    def test_cancel_as_end_returns_closes_without_drain(self):
        class CancelledSink(Sink):
            def drain(self):
                self.lifecycle.append('drain')

            def close(self):
                self.lifecycle.append('close')
                super().close()

        sink = CancelledSink()
        sink.lifecycle = []
        failures = []
        receiver = r.StagedReceiver(TOKEN, lambda: sink, failures.append,
                                    test_only=True, drain_on_eos=True)
        receiver.prepare(41)
        original_record = r.record

        def cancel_on_end(sock, stopped):
            message = original_record(sock, stopped)
            if message == (4, b''):
                self.assertTrue(receiver.cancel_epoch(41))
            return message

        left, right = socket.socketpair()
        with left, right, patch.object(r, 'record', side_effect=cancel_on_end):
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) + pack(4))
            receiver.receive(41, right)
        self.assertEqual(sink.lifecycle, ['close'])
        self.assertEqual(receiver.state, 'stopped')
        self.assertTrue(receiver.done.is_set())
        self.assertEqual(failures, [])

    def test_pending_eos_drain_retains_receiver_until_final_close(self):
        entered, release = threading.Event(), threading.Event()
        calls, errors = [], []

        class HeldDrainSink(Sink):
            def drain_with_cancel(self, cancel):
                if cancel is not receiver.cancel:
                    raise AssertionError('wrong route cancellation event')
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test gate was not released')
                raise RuntimeError('drain interrupted after stop')

            def close(self):
                calls.append('close')
                super().close()

        receiver = r.StagedReceiver(TOKEN, HeldDrainSink, lambda epoch: errors.append(epoch),
                                    test_only=True, drain_on_eos=True)
        receiver.prepare(41)
        left, right = socket.socketpair()
        with left, right:
            def receive():
                try:
                    receiver.receive(41, right)
                except Exception as exc:
                    errors.append(exc)

            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) + pack(4))
            worker = threading.Thread(target=receive, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(2), 'receiver never entered sink drain')
                with self.assertRaisesRegex(RuntimeError, 'receiver teardown timed out'):
                    receiver.stop(41, timeout=0)
                self.assertTrue(receiver.cancel.is_set())
                self.assertFalse(receiver.done.is_set())
                self.assertEqual(calls, [])
                with self.assertRaisesRegex(r.ProtocolError, 'stale or active epoch'):
                    receiver.prepare(42)
            finally:
                release.set()
                worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(calls, ['close'])
        self.assertTrue(receiver.done.is_set())
        self.assertEqual(receiver.state, 'stopped')
        self.assertIsNone(receiver.failure_reason)

    def test_explicit_end_drains_sink_before_close(self):
        class DrainSink(Sink):
            def __init__(self):
                super().__init__()
                self.lifecycle = []
            def drain(self):
                self.lifecycle.append('drain')
            def close(self):
                self.lifecycle.append('close')
                super().close()

        sink = DrainSink()
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None,
                                    test_only=True, drain_on_eos=True)
        receiver.prepare(41)
        left, right = socket.socketpair()
        with left, right:
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) + pack(4))
            receiver.receive(41, right)
        self.assertEqual(sink.lifecycle, ['drain', 'close'])
        self.assertEqual(receiver.state, 'stopped')
        self.assertIsNone(receiver.failure_reason)

    def test_explicit_end_drain_failure_fails_epoch_and_still_closes(self):
        class BrokenDrainSink(Sink):
            def __init__(self):
                super().__init__()
                self.closed_after_drain_failure = False
            def drain(self):
                raise RuntimeError('private drain detail')
            def close(self):
                self.closed_after_drain_failure = True
                super().close()

        sink = BrokenDrainSink()
        failures = []
        receiver = r.StagedReceiver(TOKEN, lambda: sink, failures.append,
                                    test_only=True, drain_on_eos=True)
        receiver.prepare(42)
        left, right = socket.socketpair()
        with left, right:
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) + pack(4))
            receiver.receive(42, right)
        self.assertTrue(sink.closed_after_drain_failure)
        self.assertEqual(receiver.state, 'failed')
        self.assertEqual(receiver.failure_reason, 'other receiver error')
        self.assertEqual(failures, [42])

    def test_sink_close_failure_fails_epoch_and_reports_safe_failure(self):
        class BrokenCloseSink(Sink):
            def close(self):
                raise RuntimeError('private close detail')

        sink = BrokenCloseSink()
        failures = []
        failure_reported = threading.Event()

        def on_failure(epoch):
            failures.append(epoch)
            failure_reported.set()

        receiver = r.StagedReceiver(TOKEN, lambda: sink, on_failure,
                                    test_only=True, drain_on_eos=True)
        receiver.prepare(43)
        left, right = socket.socketpair()
        with left, right:
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)) + pack(4))
            receiver.receive(43, right)

        self.assertTrue(failure_reported.wait(1), 'close failure was not reported')
        self.assertEqual(receiver.state, 'failed')
        self.assertEqual(receiver.failure_reason, 'other receiver error')
        self.assertEqual(failures, [43])
        self.assertTrue(receiver.done.is_set())

    def test_sink_close_failure_during_stop_is_not_reported_clean(self):
        class BrokenCloseSink(Sink):
            def close(self):
                raise RuntimeError('private close detail')

        failures = []
        failure_reported = threading.Event()

        def on_failure(epoch):
            failures.append(epoch)
            failure_reported.set()

        receiver = r.StagedReceiver(TOKEN, BrokenCloseSink, on_failure, test_only=True)
        receiver.prepare(44)
        left, right = socket.socketpair()
        worker_errors = []

        def run_receiver():
            try:
                receiver.receive(44, right)
            except Exception as exc:
                worker_errors.append(type(exc))

        with left, right:
            worker = threading.Thread(target=run_receiver, daemon=True)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(44, 2))
            receiver.stop(44)
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertTrue(failure_reported.wait(1), 'stop close failure was not reported')
        self.assertEqual(receiver.state, 'failed')
        self.assertEqual(receiver.failure_reason, 'other receiver error')
        self.assertEqual(failures, [44])
        self.assertEqual(worker_errors, [])
        self.assertTrue(receiver.done.is_set())

    def test_committed_timed_sink_receives_packet_timebase_and_distinct_epochs(self):
        packet_written = threading.Event()

        class TimedSink(Sink):
            def __init__(self):
                super().__init__()
                self.timed_packets = []

            def write(self, data):
                raise AssertionError('timed sink must not receive a byte-only write')

            def write_packet(self, data, **metadata):
                self.timed_packets.append((data, metadata))
                packet_written.set()

        sink = TimedSink()
        errors = []
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None,
                                    test_only=True)
        receiver.prepare(41)
        left, right = socket.socketpair()

        def run():
            try:
                receiver.receive(41, right)
            except Exception as exc:
                errors.append(exc)

        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            stream_config = dict(CFG, time_base_num=1001, time_base_den=90_000)
            left.sendall(r.MAGIC + pack(1, json.dumps(stream_config).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(41, 2))
            receiver.commit(41)
            pts, dts = 91_091, r.UNKNOWN_TS
            left.sendall(pack(2, struct.pack('>Qqq', 1, pts, dts) + frame()))
            self.assertTrue(packet_written.wait(2))
            receiver.stop(41)
            worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(sink.closed)
        self.assertEqual(sink.timed_packets, [(frame(), {
            'route_epoch': 41,
            'generation': 1,
            'pts': pts,
            'dts': dts,
            'time_base_num': 1001,
            'time_base_den': 90_000,
        })])

    def test_committed_seek_reset_tears_down_old_decoder_before_new_generation(self):
        packet_written = threading.Event()

        class TimedSink(Sink):
            def __init__(self):
                super().__init__()
                self.timed_packets = []

            def write_packet(self, data, **metadata):
                self.timed_packets.append((data, metadata))
                packet_written.set()

        sink = TimedSink()
        failures, errors = [], []
        receiver = r.StagedReceiver(
            TOKEN, lambda: sink, failures.append, test_only=True)
        receiver.prepare(43)
        left, right = socket.socketpair()

        def run():
            try:
                receiver.receive(43, right)
            except r.ProtocolError as exc:
                errors.append(exc)

        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(43, 2))
            receiver.commit(43)

            old_packet = pack(2, struct.pack('>Qqq', 1, 100, 90) + frame())
            seek_reset = pack(3, struct.pack('>Q', 2))
            new_packet = pack(2, struct.pack('>Qqq', 2, 200, 190) + frame())
            left.sendall(old_packet + seek_reset + new_packet)
            self.assertTrue(packet_written.wait(2))
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertEqual(len(sink.timed_packets), 1)
        self.assertEqual(sink.timed_packets[0][1]['generation'], 1)
        self.assertTrue(sink.closed)
        self.assertEqual(receiver.state, 'failed')
        self.assertEqual(receiver.failure_reason,
                         'reset or invalid record requires teardown')
        self.assertEqual(failures, [43])
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), 'reset or invalid record requires teardown')

    def test_timed_sink_failure_does_not_fall_back_or_leak_detail(self):
        notified = threading.Event()
        failures = []

        class BrokenTimedSink(Sink):
            def __init__(self):
                super().__init__()
                self.legacy_write_called = False

            def write(self, data):
                self.legacy_write_called = True

            def write_packet(self, data, **metadata):
                raise RuntimeError('private timed-sink detail')

        sink = BrokenTimedSink()

        def on_failure(epoch):
            failures.append(epoch)
            notified.set()

        receiver = r.StagedReceiver(TOKEN, lambda: sink, on_failure, test_only=True)
        receiver.prepare(42)
        left, right = socket.socketpair()
        errors = []

        def run():
            try:
                receiver.receive(42, right)
            except Exception as exc:
                errors.append(exc)

        with left, right:
            with self.assertLogs('quest_audio_receiver', level='WARNING') as captured:
                worker = threading.Thread(target=run)
                worker.start()
                left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                             pack(3, struct.pack('>Q', 1)))
                self.assertEqual(r.record(left)[0], 5)
                self.assertTrue(receiver.wait_ready(42, 2))
                receiver.commit(42)
                left.sendall(pack(2, struct.pack('>Qqq', 1, 10, r.UNKNOWN_TS) + frame()))
                worker.join(2)
                self.assertFalse(worker.is_alive())

        rendered = '\n'.join(captured.output)
        self.assertTrue(notified.wait(2))
        self.assertEqual(failures, [42])
        self.assertTrue(errors)
        self.assertEqual(receiver.failure_reason, 'other receiver error')
        self.assertTrue(sink.closed)
        self.assertFalse(sink.legacy_write_called)
        self.assertIn('other receiver error', rendered)
        self.assertNotIn('private timed-sink detail', rendered)

    def test_partial_record_eof_and_idle_timeout_fail_epoch_with_safe_diagnostics(self):
        cases = (
            ('partial_header_eof', b'\x02\x00', 'unexpected EOF', False),
            ('partial_header_timeout', b'\x02\x00', 'stream idle timeout', True),
        )
        for name, partial, expected_reason, timeout_after_partial in cases:
            with self.subTest(case=name):
                sink = Sink()
                callback = threading.Event()
                failures = []

                class FakeClock:
                    now = 0
                    def monotonic(self):
                        return self.now

                clock = FakeClock()

                class ScriptedSocket:
                    def __init__(self, chunks):
                        self.chunks = list(chunks)
                        self.sent = []
                    def settimeout(self, value):
                        self.timeout = value
                    def recv(self, size):
                        if self.chunks:
                            chunk = self.chunks.pop(0)
                            if len(chunk) > size:
                                self.chunks.insert(0, chunk[size:])
                                return chunk[:size]
                            return chunk
                        if timeout_after_partial:
                            clock.now += 11
                            raise socket.timeout()
                        return b''
                    def sendall(self, data):
                        self.sent.append(data)
                    def shutdown(self, how):
                        pass

                wire = (r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                        pack(3, struct.pack('>Q', 1)) + partial)
                sock = ScriptedSocket([wire])
                def on_failure(epoch):
                    failures.append(epoch)
                    callback.set()

                receiver = r.StagedReceiver(
                    TOKEN, lambda: sink, on_failure, test_only=True)
                receiver.prepare(31)
                if timeout_after_partial:
                    # read_exact gets a fresh deadline at 0 and sees the
                    # scripted timeout at 11 seconds, without sleeping.
                    with patch.object(r.time, 'monotonic', side_effect=clock.monotonic):
                        with self.assertLogs('quest_audio_receiver', level='WARNING') as captured:
                            with self.assertRaisesRegex(r.ProtocolError, expected_reason):
                                receiver.receive(31, sock)
                else:
                    with self.assertLogs('quest_audio_receiver', level='WARNING') as captured:
                        with self.assertRaisesRegex(r.ProtocolError, expected_reason):
                            receiver.receive(31, sock)

                self.assertTrue(callback.wait(1))
                self.assertEqual(failures, [31])
                self.assertEqual(receiver.state, 'failed')
                self.assertEqual(receiver.failure_reason, expected_reason)
                self.assertTrue(sink.closed)
                self.assertEqual(receiver.last_received_sequence, 0)
                self.assertIn(expected_reason, '\n'.join(captured.output))
                self.assertNotIn(TOKEN, '\n'.join(captured.output))

    def test_receiver_reports_only_safe_failure_category(self):
        receiver = r.StagedReceiver(TOKEN, Sink, lambda epoch: None, test_only=True)
        receiver.prepare(1)
        left, right = socket.socketpair()
        errors = []
        def run():
            try:
                receiver.receive(1, right)
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)
        with self.assertLogs('quest_audio_receiver', level='WARNING') as captured:
            with left, right:
                worker = threading.Thread(target=run)
                worker.start()
                left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                             pack(3, struct.pack('>Q', 1)))
                self.assertEqual(r.record(left)[0], 5)
                left.shutdown(socket.SHUT_WR)
                worker.join(2)
                self.assertFalse(worker.is_alive())
        self.assertTrue(errors)
        self.assertTrue(any('unexpected EOF' in entry for entry in captured.output))
        self.assertFalse(any(TOKEN in entry for entry in captured.output))

    def test_stale_sink_failure_after_stop_does_not_cancel_new_epoch(self):
        class AsyncSink(Sink):
            def __init__(self):
                super().__init__()
                self.failure_event = threading.Event()
        sink = AsyncSink()
        failures = []
        receiver = r.StagedReceiver(TOKEN, lambda: sink, failures.append, test_only=True)
        receiver.prepare(1)
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(1, right)
            except (r.ProtocolError, OSError):
                pass
        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            receiver.stop(1)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            receiver.prepare(2)
            sink.failure_event.set()
            self.assertFalse(receiver.cancel.wait(.2))
            self.assertEqual(receiver.state, 'preparing')
            self.assertEqual(failures, [])
            receiver.stop(2)

    def test_callback_fault_is_observed_by_receiver_worker_and_revokes_route(self):
        class CallbackFaultSink(Sink):
            def __init__(self):
                super().__init__()
                self.failure_event = threading.Event()
                self.callback_fault = False

        sink = CallbackFaultSink()
        failures = []
        receiver = r.StagedReceiver(TOKEN, lambda: sink, failures.append, test_only=True)
        receiver.prepare(41)
        left, right = socket.socketpair()

        def run():
            try:
                receiver.receive(41, right)
            except (r.ProtocolError, OSError):
                pass

        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            sink.callback_fault = True
            self.assertTrue(receiver.cancel.wait(2),
                            'receiver did not observe callback fault')
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertTrue(sink.closed)
        self.assertEqual(failures, [41])

    def test_stop_has_one_final_sink_close_owner(self):
        class CountingSink(Sink):
            def __init__(self):
                super().__init__()
                self.close_calls = 0
            def close(self):
                self.close_calls += 1
                super().close()

        sink = CountingSink()
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None, test_only=True)
        receiver.prepare(9)
        left, right = socket.socketpair()
        errors = []

        def run():
            try:
                receiver.receive(9, right)
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)

        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(9, 2))
            receiver.stop(9)
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertTrue(sink.closed)
        self.assertEqual(sink.close_calls, 1)
        self.assertEqual(errors, [])

    def test_stop_timeout_does_not_close_sink_concurrently_with_write(self):
        entered = threading.Event()
        release = threading.Event()

        class GatedSink(Sink):
            def __init__(self):
                super().__init__()
                self.close_calls = 0
            def write(self, data):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('test write gate timed out')
                super().write(data)
            def close(self):
                self.close_calls += 1
                super().close()

        sink = GatedSink()
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None, test_only=True)
        receiver.prepare(10)
        left, right = socket.socketpair()
        errors = []

        def run():
            try:
                receiver.receive(10, right)
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)

        worker = threading.Thread(target=run)
        with left, right:
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(10, 2))
            receiver.commit(10)
            left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
            self.assertTrue(entered.wait(2))

            with self.assertRaisesRegex(RuntimeError, 'receiver teardown timed out'):
                receiver.stop(10, timeout=.02)
            self.assertFalse(sink.closed)
            self.assertEqual(sink.close_calls, 0)

            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertTrue(sink.closed)
        self.assertEqual(sink.close_calls, 1)
        self.assertEqual(len(sink.writes), 1)
        self.assertEqual(errors, [])

    def test_opt_in_inflight_record_fence(self):
        header_read = threading.Event()
        header = struct.pack('>BI', 2, 24 + len(frame()))

        class ObservedSocket:
            def __init__(self, sock):
                self.sock = sock
            def settimeout(self, value):
                self.sock.settimeout(value)
            def recv(self, size):
                data = self.sock.recv(size)
                if data == header:
                    header_read.set()
                return data
            def sendall(self, data):
                self.sock.sendall(data)
            def shutdown(self, how):
                self.sock.shutdown(how)

        sink, errors = Sink(), []
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None,
                                    test_only=True, fence_inflight=True)
        receiver.prepare(1)
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(1, ObservedSocket(right))
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)
        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(receiver.wait_ready(1, 1))
            left.sendall(header)
            self.assertTrue(header_read.wait(2))
            receiver.commit(1)
            left.sendall(struct.pack('>Qqq', 1, 0, 0) + frame() +
                         pack(2, struct.pack('>Qqq', 1, 1, 1) + frame()) + pack(4))
            worker.join(2)
            self.assertFalse(worker.is_alive())
        self.assertEqual(sink.writes, [frame()])
        self.assertTrue(sink.closed)
        self.assertTrue(errors)

    def test_commit_fence_and_disconnect(self):
        sinks, failures, errors = [], [], []
        notified = threading.Event()
        def factory():
            sink = Sink()
            sinks.append(sink)
            return sink
        def failure(epoch):
            failures.append(epoch)
            notified.set()
        receiver = r.StagedReceiver(TOKEN, factory, failure, test_only=True)
        receiver.prepare(7)
        with self.assertRaises(r.ProtocolError):
            receiver.commit(7)
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(7, right)
            except (r.ProtocolError, OSError) as exc:
                errors.append(exc)
        with left, right:
            thread = threading.Thread(target=run)
            thread.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left), (5, struct.pack('>Q', 1)))
            self.assertTrue(receiver.wait_ready(7, 1))
            self.assertEqual(sinks[0].writes, [])
            with self.assertRaises(r.ProtocolError):
                receiver.commit(6)
            receiver.commit(7)
            left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()) + pack(4))
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sinks[0].writes, [frame()])
        self.assertTrue(sinks[0].closed)
        self.assertTrue(notified.wait(2))
        self.assertEqual(failures, [7])
        self.assertTrue(errors)
        with self.assertRaises(r.ProtocolError):
            receiver.prepare(7)

    def test_precommit_drop_reset_and_stop(self):
        sinks, failures = [], []
        notified = threading.Event()
        def factory():
            sink = Sink()
            sinks.append(sink)
            return sink
        def failure(epoch):
            failures.append(epoch)
            notified.set()
        receiver = r.StagedReceiver(TOKEN, factory, failure, test_only=True)
        receiver.prepare(1)
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(1, right)
            except (r.ProtocolError, OSError):
                pass
        with left, right:
            thread = threading.Thread(target=run)
            thread.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) + pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()) + pack(3, struct.pack('>Q', 2)))
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sinks[0].writes, [])
        self.assertTrue(sinks[0].closed)
        self.assertTrue(notified.wait(2))
        self.assertEqual(failures, [1])
        receiver.prepare(2)
        receiver.stop(2)
        with self.assertRaises(r.ProtocolError):
            receiver.commit(2)

    def test_opt_in_required(self):
        for value in (False, None, 1, 'yes'):
            with self.subTest(value=value), self.assertRaisesRegex(
                    ValueError,
                    'receiver mode must be explicit|receiver requires an explicit test or ticketed mode'):
                r.StagedReceiver(
                    TOKEN, Sink, lambda epoch: None, test_only=value)
        receiver = r.StagedReceiver(
            TOKEN, Sink, lambda epoch: None, test_only=True)
        self.assertEqual(receiver.state, 'idle')

    def test_commit_fence_remains_opt_in(self):
        receiver = r.StagedReceiver(TOKEN, Sink, lambda epoch: None, test_only=True)
        self.assertFalse(receiver.fence_inflight)

    def test_opt_in_commit_fence_drops_record_whose_read_began_precommit(self):
        class ObservedSink(Sink):
            def __init__(self):
                super().__init__()
                self.wrote = threading.Event()

            def write(self, data):
                super().write(data)
                self.wrote.set()

        sink = ObservedSink()
        receiver = r.StagedReceiver(TOKEN, lambda: sink, lambda epoch: None,
                                    test_only=True, fence_inflight=True)
        self.assertTrue(receiver.fence_inflight)
        receiver.prepare(41)
        left, right = socket.socketpair()
        record_read_waiting = threading.Event()
        release_record_read = threading.Event()

        class PausedRecordRead:
            def __init__(self, sock):
                self.sock = sock
                self.pause_next_read = False

            def settimeout(self, value):
                self.sock.settimeout(value)

            def recv(self, size):
                if self.pause_next_read:
                    self.pause_next_read = False
                    record_read_waiting.set()
                    if not release_record_read.wait(2):
                        raise TimeoutError('test did not release record read')
                return self.sock.recv(size)

            def sendall(self, data):
                self.sock.sendall(data)
                self.pause_next_read = True

            def shutdown(self, how):
                self.sock.shutdown(how)

        errors = []

        def receive():
            try:
                receiver.receive(41, PausedRecordRead(right))
            except (r.ProtocolError, OSError):
                errors.append(True)

        with left, right:
            worker = threading.Thread(target=receive)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            self.assertTrue(record_read_waiting.wait(2))

            # The first packet is already buffered in TCP when the route commits,
            # but this receiver read began while it was only prepared.
            left.sendall(pack(2, struct.pack('>Qqq', 1, 0, 0) + frame()))
            receiver.commit(41)
            release_record_read.set()

            # A second packet begins a new read after commit and may reach the
            # injected fake sink. TCP ordering makes the first packet process first.
            left.sendall(pack(2, struct.pack('>Qqq', 1, 1, 1) + frame()))
            self.assertTrue(sink.wrote.wait(2))
            receiver.stop(41, timeout=2)
            worker.join(2)
            self.assertFalse(worker.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(sink.writes, [frame()])
        self.assertEqual(receiver.last_received_sequence, 2)
        self.assertTrue(sink.closed)

    def test_stop_cancels_read_even_when_shutdown_does_not_wake_socket(self):
        class NoWakeSocket:
            def __init__(self, sock):
                self.sock = sock
            def settimeout(self, value):
                self.sock.settimeout(value)
            def recv(self, size):
                return self.sock.recv(size)
            def sendall(self, data):
                self.sock.sendall(data)
            def shutdown(self, how):
                pass
        failures = []
        receiver = r.StagedReceiver(TOKEN, Sink, failures.append, test_only=True)
        receiver.prepare(1)
        left, right = socket.socketpair()
        def run():
            try:
                receiver.receive(1, NoWakeSocket(right))
            except (r.ProtocolError, OSError):
                pass
        with left, right:
            worker = threading.Thread(target=run)
            worker.start()
            left.sendall(r.MAGIC + pack(1, json.dumps(CFG).encode()) +
                         pack(3, struct.pack('>Q', 1)))
            self.assertEqual(r.record(left)[0], 5)
            receiver.stop(1, timeout=2)
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])
        receiver.prepare(2)
        receiver.stop(2)

if __name__ == '__main__':
    unittest.main()
