import json
import socket
import struct
import threading
import time
import unittest
from unittest import mock

from audio_timing import MappedPcmQueue
import quest_audio_receiver as receiver_module
from quest_audio_receiver import StagedReceiver
from scheduled_live_ticket import LiveStartBinding
from test_quest_audio_receiver import CFG, TOKEN, frame, pack
from timestamped_decode_receiver import TimestampedDecodeReceiverSink
from timestamped_decode_session import (
    DecodeSessionState,
    DecodedAudioFrame,
    DecoderGeneration,
    SAMPLE_RATE,
    SAMPLES_PER_AC3_FRAME,
    TimestampedDecodeSession,
)


def pcm(value):
    return struct.pack('<f', value) * (SAMPLES_PER_AC3_FRAME * 6)


class FakeDecoder:
    def __init__(self, identity, *, flush_gate=None, flush_entered=None):
        self.identity = identity
        self.flush_gate = flush_gate
        self.flush_entered = flush_entered
        self.calls = []
        self.flush_calls = 0
        self.closed = False

    def _frame(self, pts, value):
        return DecodedAudioFrame(
            identity=self.identity,
            pts=pts,
            time_base_num=1,
            time_base_den=SAMPLE_RATE,
            sample_rate=SAMPLE_RATE,
            channels=6,
            sample_count=SAMPLES_PER_AC3_FRAME,
            pcm_f32le=pcm(value),
        )

    def decode(self, packet):
        self.calls.append(packet)
        return (self._frame(packet.pts, 0.1),)

    def flush(self):
        self.flush_calls += 1
        if self.flush_entered is not None:
            self.flush_entered.set()
        if self.flush_gate is not None and not self.flush_gate.wait(2):
            raise TimeoutError('fake decoder flush gate was not released')
        if not self.calls:
            return ()
        return (self._frame(
            self.calls[-1].pts + SAMPLES_PER_AC3_FRAME, 0.2),)

    def close(self):
        self.closed = True


class TimestampedDecodeReceiverTests(unittest.TestCase):
    def make_route(self, *, decoder=None):
        identity = DecoderGeneration(41, 1)
        if decoder is None:
            decoder = FakeDecoder(identity)
        session = TimestampedDecodeSession(
            identity,
            origin_pts=0,
            time_base_num=1,
            time_base_den=SAMPLE_RATE,
            decoder_factory=lambda: decoder,
        )
        sink_holder = {}
        failures = []
        failure_event = threading.Event()

        def on_failure(epoch):
            failures.append(epoch)
            failure_event.set()

        def make_sink():
            sink = TimestampedDecodeReceiverSink(
                session, route_epoch=identity.route_epoch,
                generation=identity.generation, test_only=True)
            sink_holder['sink'] = sink
            return sink

        receiver = StagedReceiver(
            TOKEN, make_sink, on_failure, test_only=True, drain_on_eos=True)
        receiver.prepare(identity.route_epoch)
        left, right = socket.socketpair()
        errors = []

        def run_receiver():
            try:
                receiver.receive(identity.route_epoch, right)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_receiver, daemon=True)
        worker.start()
        left.sendall(
            receiver_module.MAGIC
            + pack(1, json.dumps(CFG).encode())
            + pack(3, struct.pack('>Q', identity.generation))
        )
        self.assertEqual(receiver_module.record(left)[0], 5)
        self.assertTrue(receiver.wait_ready(identity.route_epoch, 2))
        receiver.commit(identity.route_epoch)
        return (identity, decoder, session, receiver, left, right, worker,
                errors, failures, failure_event, sink_holder)

    @staticmethod
    def send_packet(left, identity):
        left.sendall(pack(
            2, struct.pack('>Qqq', identity.generation, 0, 0)
            + frame() + frame()))

    @staticmethod
    def close_route(left, right, worker):
        left.close()
        right.close()
        worker.join(2)

    def test_only_explicit_end_flushes_and_completes_decoder_generation(self):
        (identity, decoder, session, receiver, left, right, worker, errors,
         failures, _, _) = self.make_route()
        self.send_packet(left, identity)
        first = session.take_output(timeout=1)
        self.assertIsNotNone(first)
        self.assertEqual(first.sample_offset, 0)

        left.sendall(pack(4))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(failures, [])
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        self.assertEqual(decoder.flush_calls, 1)
        self.assertTrue(decoder.closed)
        tail = session.take_output()
        self.assertIsNotNone(tail)
        self.assertEqual(tail.sample_offset, SAMPLES_PER_AC3_FRAME)
        self.assertEqual(receiver.state, 'stopped')
        self.close_route(left, right, worker)

    def test_decoded_receiver_output_primes_exact_bound_pcm_queue(self):
        (identity, decoder, session, receiver, left, right, worker, errors,
         failures, _, _) = self.make_route()
        binding = LiveStartBinding(
            clock_domain_id='a' * 32,
            route_epoch=identity.route_epoch,
            route_session='test-route-session',
            state_revision=12,
            media_id='test-media',
            media_generation=3,
            stream_index=2,
            roster_generation=4,
            participants=frozenset(('headset-a', 'headset-b')),
        )
        start_ns = time.monotonic_ns() + 60_000_000_000
        queue = MappedPcmQueue(
            identity, start_sample_offset=0, start_ns=start_ns,
            pipeline_binding=binding)

        self.send_packet(left, identity)
        left.sendall(pack(4))
        worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(failures, [])
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        for expected_offset in (0, SAMPLES_PER_AC3_FRAME):
            block = session.take_output(timeout=1)
            self.assertIsNotNone(block)
            self.assertEqual(block.sample_offset, expected_offset)
            queue.submit(block, time.monotonic_ns())
        evidence = queue.priming_evidence(time.monotonic_ns())
        self.assertEqual(evidence.pipeline_binding, binding)
        self.assertEqual(evidence.start_ns, start_ns)
        self.assertEqual(evidence.queued_samples, 2 * SAMPLES_PER_AC3_FRAME)
        self.assertEqual(evidence.queued_blocks, 2)
        self.close_route(left, right, worker)

    def test_unexpected_transport_eof_cancels_without_decoder_flush(self):
        (identity, decoder, session, receiver, left, right, worker, errors,
         failures, failure_event, _) = self.make_route()
        self.send_packet(left, identity)
        self.assertIsNotNone(session.take_output(timeout=1))
        left.shutdown(socket.SHUT_WR)
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertEqual(decoder.flush_calls, 0)
        self.assertIsNone(session.take_output())
        self.assertTrue(failure_event.wait(1))
        self.assertEqual(failures, [identity.route_epoch])
        self.assertEqual(len(errors), 1)
        self.close_route(left, right, worker)

    def test_reset_after_initial_generation_fails_closed_without_flush(self):
        (identity, decoder, session, receiver, left, right, worker, errors,
         failures, failure_event, _) = self.make_route()
        self.send_packet(left, identity)
        self.assertIsNotNone(session.take_output(timeout=1))
        left.sendall(pack(3, struct.pack('>Q', 2)))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertEqual(decoder.flush_calls, 0)
        self.assertTrue(failure_event.wait(1))
        self.assertEqual(failures, [identity.route_epoch])
        self.close_route(left, right, worker)

    def test_cancellation_during_end_flush_discards_late_pcm(self):
        identity = DecoderGeneration(41, 1)
        entered, release = threading.Event(), threading.Event()
        decoder = FakeDecoder(
            identity, flush_gate=release, flush_entered=entered)
        (identity, decoder, session, receiver, left, right, worker, errors,
         failures, _, sink_holder) = self.make_route(decoder=decoder)
        self.send_packet(left, identity)
        self.assertIsNotNone(session.take_output(timeout=1))
        left.sendall(pack(4))
        self.assertTrue(entered.wait(1))

        with self.assertRaisesRegex(RuntimeError, 'teardown timed out'):
            receiver.stop(identity.route_epoch, timeout=0)
        self.assertTrue(sink_holder['sink'].cancel_observed.wait(1))
        release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(failures, [])
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertTrue(decoder.closed)
        self.assertIsNone(session.take_output())
        self.close_route(left, right, worker)

    def test_route_teardown_without_end_cancels_without_flush(self):
        (identity, decoder, session, receiver, left, right, worker, errors,
         failures, _, _) = self.make_route()
        self.send_packet(left, identity)
        self.assertIsNotNone(session.take_output(timeout=1))

        receiver.stop(identity.route_epoch)
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(failures, [])
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertEqual(decoder.flush_calls, 0)
        self.assertTrue(decoder.closed)
        self.assertIsNone(session.take_output())
        self.close_route(left, right, worker)

    def test_wrong_receiver_epoch_cannot_construct_decoder_sink(self):
        identity = DecoderGeneration(41, 1)
        decoder = FakeDecoder(identity)
        session = TimestampedDecodeSession(
            identity, origin_pts=0, time_base_num=1,
            time_base_den=SAMPLE_RATE, decoder_factory=lambda: decoder)
        with self.assertRaisesRegex(ValueError, 'test-only'):
            TimestampedDecodeReceiverSink(
                session, route_epoch=identity.route_epoch,
                generation=identity.generation)
        self.assertEqual(session.state, DecodeSessionState.CREATED)
        with self.assertRaisesRegex(ValueError, 'identity does not match'):
            TimestampedDecodeReceiverSink(
                session, route_epoch=42, generation=identity.generation,
                test_only=True)
        self.assertEqual(session.state, DecodeSessionState.CREATED)
        self.assertEqual(decoder.calls, [])

    def test_write_packet_requires_exact_integer_route_and_generation_identity(self):
        identity = DecoderGeneration(1, 1)
        session = mock.Mock()
        session.identity = identity
        session.state = DecodeSessionState.CREATED
        sink = TimestampedDecodeReceiverSink(
            session, route_epoch=1, generation=1, test_only=True)

        invalid_identities = (
            dict(route_epoch=True, generation=1),
            dict(route_epoch=1.0, generation=1),
            dict(route_epoch=1, generation=True),
            dict(route_epoch=1, generation=1.0),
        )
        for supplied in invalid_identities:
            with self.subTest(supplied=supplied), self.assertRaisesRegex(
                    ValueError, 'different receiver route/generation'):
                sink.write_packet(
                    frame(), **(supplied | dict(
                        pts=0, dts=0, time_base_num=1,
                        time_base_den=SAMPLE_RATE)))
        session.admit.assert_not_called()

        sink.write_packet(
            frame(), route_epoch=1, generation=1, pts=0, dts=0,
            time_base_num=1, time_base_den=SAMPLE_RATE)
        session.admit.assert_called_once()
        admitted = session.admit.call_args.args[0]
        self.assertEqual(admitted.identity, identity)
        self.assertEqual((admitted.pts, admitted.dts), (0, 0))


if __name__ == '__main__':
    unittest.main()
