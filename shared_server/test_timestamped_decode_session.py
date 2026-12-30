import struct
import threading
import unittest

from ticketed_audio_diagnostics import DecodedPcmQueueFull
from timestamped_decode_session import (
    DecodeSessionState,
    DecodedAudioFrame,
    DecoderGeneration,
    SAMPLE_RATE,
    SAMPLES_PER_AC3_FRAME,
    TimedAc3Packet,
    TimestampedDecodeSession,
)


def ac3_frame():
    # Minimal structurally valid 48 kHz, 5.1(side), 32 kbit/s AC-3 frame.
    return bytes((0x0B, 0x77, 0, 0, 0, 0, 0xE1)) + bytes(121)


def pcm_frame(value=0.0, sample_count=SAMPLES_PER_AC3_FRAME):
    return struct.pack('<f', value) * (sample_count * 6)


def packet(identity, pts, *, data=None, dts=None, time_base_num=1,
           time_base_den=SAMPLE_RATE):
    return TimedAc3Packet(
        data=ac3_frame() if data is None else data,
        identity=identity,
        pts=pts,
        dts=pts if dts is None else dts,
        time_base_num=time_base_num,
        time_base_den=time_base_den,
    )


def decoded(identity, pts, *, value=0.0, sample_count=SAMPLES_PER_AC3_FRAME,
            time_base_num=1, time_base_den=SAMPLE_RATE, channels=6,
            sample_rate=SAMPLE_RATE, pcm=None):
    return DecodedAudioFrame(
        identity=identity,
        pts=pts,
        time_base_num=time_base_num,
        time_base_den=time_base_den,
        sample_rate=sample_rate,
        channels=channels,
        sample_count=sample_count,
        pcm_f32le=pcm_frame(value, sample_count) if pcm is None else pcm,
    )


class ScriptedDecoder:
    def __init__(self, *, outputs=(), decode_outputs=None, flush_outputs=(),
                 decode_gate=None, entered=None, events=None):
        self.outputs = outputs
        self.decode_outputs = decode_outputs
        self.flush_outputs = flush_outputs
        self.decode_gate = decode_gate
        self.entered = entered
        self.events = events
        self.calls = []
        self.owner_threads = []

    def decode(self, item):
        self.owner_threads.append(threading.get_ident())
        self.calls.append(item)
        if self.entered is not None:
            self.entered.set()
        if self.decode_gate is not None:
            if not self.decode_gate.wait(2):
                raise TimeoutError('test decoder gate was not released')
        if self.decode_outputs is not None:
            return self.decode_outputs[len(self.calls) - 1]
        return self.outputs

    def flush(self):
        self.owner_threads.append(threading.get_ident())
        if self.events is not None:
            self.events.append('flush')
        return self.flush_outputs

    def close(self):
        self.owner_threads.append(threading.get_ident())
        if self.events is not None:
            self.events.append('close')


class TimestampedDecodeSessionTests(unittest.TestCase):
    def make_session(self, identity, decoder, *, origin_pts=0,
                     time_base_num=1, time_base_den=SAMPLE_RATE,
                     factory=None, **kwargs):
        return TimestampedDecodeSession(
            identity,
            origin_pts=origin_pts,
            time_base_num=time_base_num,
            time_base_den=time_base_den,
            decoder_factory=(lambda: decoder) if factory is None else factory,
            **kwargs,
        )

    def test_wait_ready_blocks_until_decoder_factory_finishes(self):
        identity = DecoderGeneration(4, 8)
        factory_entered = threading.Event()
        factory_release = threading.Event()
        decoders = []

        def delayed_factory():
            factory_entered.set()
            if not factory_release.wait(2):
                raise TimeoutError('test decoder factory release timed out')
            decoder = ScriptedDecoder()
            decoders.append(decoder)
            return decoder

        session = self.make_session(
            identity, None, factory=delayed_factory).start()
        self.assertTrue(factory_entered.wait(1))
        self.assertFalse(session.wait_ready(timeout=0.01))
        factory_release.set()
        self.assertTrue(session.wait_ready(timeout=1))
        self.assertIsNotNone(session.worker_ident)
        session.cancel()
        self.assertTrue(session.join(1))
        self.assertEqual(decoders[0].owner_threads, [session.worker_ident])

    def test_maps_timestamped_pcm_frames_to_exact_offsets_and_preserves_gap(self):
        identity = DecoderGeneration(4, 9)
        decoder = ScriptedDecoder(decode_outputs=(
            (decoded(identity, 0, value=0.1),),
            (decoded(identity, 4 * SAMPLES_PER_AC3_FRAME, value=0.2),),
        ))
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        session.admit(packet(identity, 2 * SAMPLES_PER_AC3_FRAME))
        session.finish_input()

        self.assertTrue(session.join(2))
        blocks = (session.take_output(), session.take_output())
        self.assertEqual([block.sample_offset for block in blocks],
                         [0, 4 * SAMPLES_PER_AC3_FRAME])
        self.assertEqual([block.sample_count for block in blocks],
                         [SAMPLES_PER_AC3_FRAME] * 2)
        self.assertEqual([block.identity for block in blocks], [identity, identity])
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)

    def test_decoder_pts_with_a_different_time_base_maps_rationally(self):
        identity = DecoderGeneration(4, 10)
        decoder = ScriptedDecoder(outputs=(
            decoded(identity, 32, value=0.12,
                    time_base_num=1, time_base_den=1_000),
        ))
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        session.finish_input()

        self.assertTrue(session.join(2))
        block = session.take_output()
        self.assertEqual(block.sample_offset, SAMPLE_RATE * 32 // 1_000)
        self.assertEqual(block.sample_count, SAMPLES_PER_AC3_FRAME)
        self.assertEqual((block.decoder_pts, block.decoder_time_base_num,
                          block.decoder_time_base_den), (32, 1, 1_000))
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)

    def test_eof_flush_is_published_before_completion_and_decoder_closes_on_owner(self):
        identity = DecoderGeneration(2, 1)
        events = []
        decoder = ScriptedDecoder(
            outputs=(), flush_outputs=(decoded(identity, 0, value=0.05),),
            events=events)
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        session.finish_input()

        self.assertTrue(session.join(2))
        block = session.take_output()
        self.assertEqual(block.sample_offset, 0)
        self.assertEqual(events, ['flush', 'close'])
        self.assertTrue(decoder.owner_threads)
        self.assertEqual(set(decoder.owner_threads), {session.worker_ident})
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)

    def test_cancel_during_blocked_flush_drops_late_frame(self):
        identity = DecoderGeneration(2, 7)
        flush_entered = threading.Event()
        release_flush = threading.Event()

        class BlockedFlushDecoder(ScriptedDecoder):
            def flush(self):
                self.owner_threads.append(threading.get_ident())
                flush_entered.set()
                if not release_flush.wait(2):
                    raise TimeoutError('test flush gate was not released')
                return (decoded(identity, 0, value=0.09),)

        decoder = BlockedFlushDecoder()
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        session.finish_input()
        self.assertTrue(flush_entered.wait(1))
        session.cancel()
        release_flush.set()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertIsNone(session.take_output())
        self.assertEqual(decoder.owner_threads, [session.worker_ident] * 3)

    def test_decoder_close_failure_quarantines_and_discards_pending_output(self):
        identity = DecoderGeneration(2, 8)
        close_failure = RuntimeError('injected decoder close failure')

        class CloseFailureDecoder(ScriptedDecoder):
            def close(self):
                self.owner_threads.append(threading.get_ident())
                raise close_failure

        decoder = CloseFailureDecoder(outputs=(decoded(identity, 0, value=0.1),))
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        session.finish_input()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.QUARANTINED)
        self.assertIs(session.failure, close_failure)
        self.assertIsNone(session.take_output())
        self.assertEqual(decoder.owner_threads, [session.worker_ident] * 3)

    def test_validated_output_can_be_consumed_before_generation_eof(self):
        identity = DecoderGeneration(2, 2)
        decoder = ScriptedDecoder(outputs=(decoded(identity, 0, value=0.06),))
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))

        block = session.take_output(timeout=1)
        self.assertIsNotNone(block)
        self.assertEqual(block.sample_offset, 0)
        self.assertEqual(session.state, DecodeSessionState.RUNNING)
        self.assertEqual(decoder.calls[0].identity, identity)

        session.finish_input()
        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        self.assertIsNone(session.take_output())

    def test_output_byte_budget_tracks_handoff_and_fails_closed_on_overflow(self):
        identity = DecoderGeneration(2, 4)
        frame_bytes = SAMPLES_PER_AC3_FRAME * 6 * 4
        decoder = ScriptedDecoder(decode_outputs=(
            (decoded(identity, 0, value=0.02),),
            (decoded(identity, SAMPLES_PER_AC3_FRAME, value=0.03),),
        ))
        session = self.make_session(
            identity, decoder, max_output_bytes=frame_bytes).start()
        session.admit(packet(identity, 0))
        first = session.take_output(timeout=1)
        self.assertIsNotNone(first)
        self.assertEqual(session.output_bytes, 0)
        session.admit(packet(identity, SAMPLES_PER_AC3_FRAME))
        session.finish_input()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        second = session.take_output()
        self.assertIsNotNone(second)
        self.assertEqual(second.sample_offset, SAMPLES_PER_AC3_FRAME)
        self.assertEqual(session.output_bytes, 0)

        blocked = threading.Event()
        release = threading.Event()

        class TwoFrameBurst(ScriptedDecoder):
            def decode(self, item):
                self.owner_threads.append(threading.get_ident())
                self.calls.append(item)
                blocked.set()
                if not release.wait(2):
                    raise TimeoutError('test burst gate was not released')
                return (decoded(identity, 0, value=0.04),
                        decoded(identity, SAMPLES_PER_AC3_FRAME, value=0.05))

        burst = TwoFrameBurst()
        overflowing = self.make_session(
            identity, burst, max_output_bytes=frame_bytes).start()
        overflowing.admit(packet(identity, 0))
        self.assertTrue(blocked.wait(1))
        release.set()
        self.assertTrue(overflowing.join(2))
        self.assertEqual(overflowing.state, DecodeSessionState.FAILED)
        self.assertIsInstance(overflowing.failure, DecodedPcmQueueFull)
        self.assertEqual(overflowing.output_bytes, 0)
        self.assertIsNone(overflowing.take_output())

    def test_expanded_queue_holds_the_observed_paused_start_burst(self):
        identity = DecoderGeneration(2, 5)
        frame_count = 49
        frames = tuple(
            decoded(identity, index * SAMPLES_PER_AC3_FRAME)
            for index in range(frame_count))
        decoder = ScriptedDecoder(outputs=frames)
        session = self.make_session(
            identity, decoder, max_output_blocks=64,
            max_output_bytes=2_097_152).start()
        session.admit(packet(identity, 0))
        session.finish_input()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.COMPLETED)
        self.assertEqual(
            session.output_bytes,
            frame_count * SAMPLES_PER_AC3_FRAME * 6 * 4)
        self.assertIsNone(session.failure)

    def test_later_decode_failure_does_not_recall_a_handed_off_block(self):
        identity = DecoderGeneration(2, 3)
        failure = RuntimeError('injected later decoder failure')

        class FailsOnSecondPacket(ScriptedDecoder):
            def decode(self, item):
                self.owner_threads.append(threading.get_ident())
                self.calls.append(item)
                if len(self.calls) == 1:
                    return (decoded(identity, 0, value=0.07),)
                raise failure

        decoder = FailsOnSecondPacket()
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        handed_off = session.take_output(timeout=1)
        self.assertIsNotNone(handed_off)
        self.assertEqual(handed_off.sample_offset, 0)
        self.assertEqual(session.state, DecodeSessionState.RUNNING)

        session.admit(packet(identity, SAMPLES_PER_AC3_FRAME))
        session.finish_input()
        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.FAILED)
        self.assertIs(session.failure, failure)
        self.assertIsNone(session.take_output())
        self.assertEqual(handed_off.identity, identity)

    def test_new_generation_uses_fresh_media_origin_and_zero_sample_offset(self):
        outputs = []
        sessions = []
        decoders = []
        for generation, origin in ((1, 100_000), (2, 900_000)):
            identity = DecoderGeneration(8, generation)
            decoder = ScriptedDecoder(
                outputs=(decoded(identity, origin, value=0.03),))
            decoders.append(decoder)
            session = self.make_session(
                identity, decoder, origin_pts=origin).start()
            session.admit(packet(identity, origin))
            session.finish_input()
            self.assertTrue(session.join(2))
            outputs.append(session.take_output())
            sessions.append(session)

        self.assertEqual([item.sample_offset for item in outputs], [0, 0])
        self.assertEqual([item.identity.generation for item in outputs], [1, 2])
        self.assertIsNot(sessions[0], sessions[1])
        self.assertIsNot(decoders[0], decoders[1])

    def test_cancel_drops_output_from_inflight_decode_and_close_stays_worker_owned(self):
        identity = DecoderGeneration(3, 5)
        entered = threading.Event()
        gate = threading.Event()
        decoder = ScriptedDecoder(
            outputs=(decoded(identity, 0, value=0.4),),
            decode_gate=gate,
            entered=entered,
        )
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        self.assertTrue(entered.wait(1))
        session.admit(packet(identity, SAMPLES_PER_AC3_FRAME))
        session.cancel()
        gate.set()

        self.assertTrue(session.join(2))
        self.assertIsNone(session.take_output())
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertEqual(len(decoder.calls), 1)
        self.assertEqual(set(decoder.owner_threads), {session.worker_ident})

    def test_cancel_dominates_malformed_pcm_returned_by_inflight_decode(self):
        identity = DecoderGeneration(3, 7)
        entered = threading.Event()
        gate = threading.Event()
        invalid_pcm = bytearray(pcm_frame())
        struct.pack_into('<f', invalid_pcm, 0, float('nan'))
        decoder = ScriptedDecoder(
            outputs=(decoded(identity, 0, pcm=bytes(invalid_pcm)),),
            decode_gate=gate,
            entered=entered,
        )
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        self.assertTrue(entered.wait(1))

        session.cancel()
        gate.set()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertIsNone(session.failure)
        self.assertIsNone(session.take_output())

    def test_cancel_dominates_exception_while_inflight_decode_unwinds(self):
        identity = DecoderGeneration(3, 8)
        entered = threading.Event()
        gate = threading.Event()
        late_error = RuntimeError('injected error while cancelled decode unwinds')

        class RaisesAfterGateDecoder(ScriptedDecoder):
            def decode(self, item):
                self.owner_threads.append(threading.get_ident())
                self.calls.append(item)
                entered.set()
                if not gate.wait(2):
                    raise TimeoutError('test decoder gate was not released')
                raise late_error

        decoder = RaisesAfterGateDecoder()
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        self.assertTrue(entered.wait(1))

        session.cancel()
        gate.set()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertIsNone(session.failure)
        self.assertIsNone(session.take_output())

    def test_cancel_dominates_exception_while_inflight_flush_unwinds(self):
        identity = DecoderGeneration(3, 9)
        entered = threading.Event()
        gate = threading.Event()
        late_error = RuntimeError('injected error while cancelled flush unwinds')

        class RaisesAfterFlushGateDecoder(ScriptedDecoder):
            def flush(self):
                self.owner_threads.append(threading.get_ident())
                entered.set()
                if not gate.wait(2):
                    raise TimeoutError('test flush gate was not released')
                raise late_error

        decoder = RaisesAfterFlushGateDecoder()
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        session.finish_input()
        self.assertTrue(entered.wait(1))

        session.cancel()
        gate.set()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.CANCELLED)
        self.assertIsNone(session.failure)
        self.assertIsNone(session.take_output())
        self.assertEqual(decoder.owner_threads, [session.worker_ident] * 3)

    def test_blocked_decoder_join_timeout_quarantines_even_after_late_exit(self):
        identity = DecoderGeneration(3, 6)
        entered = threading.Event()
        gate = threading.Event()
        late_frame_returned = threading.Event()

        class LateFrameDecoder(ScriptedDecoder):
            def decode(self, item):
                frames = super().decode(item)
                late_frame_returned.set()
                return frames

        decoder = LateFrameDecoder(
            outputs=(decoded(identity, 0, value=0.08),),
            decode_gate=gate,
            entered=entered,
        )
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0))
        self.assertTrue(entered.wait(1))
        queued_packet = packet(identity, SAMPLES_PER_AC3_FRAME)
        session.admit(queued_packet)
        self.assertEqual(session.queued_bytes, len(queued_packet.data))
        session.cancel()
        self.assertEqual(session.queued_bytes, 0)

        self.assertFalse(session.join(0.01))
        self.assertEqual(session.state, DecodeSessionState.QUARANTINED)
        gate.set()
        self.assertTrue(late_frame_returned.wait(1))
        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.QUARANTINED)
        self.assertIsNone(session.take_output())
        self.assertEqual(len(decoder.calls), 1)
        self.assertEqual(decoder.owner_threads, [session.worker_ident,
                                                 session.worker_ident])

    def test_encoded_queue_overflow_fails_closed_without_silent_drop(self):
        identity = DecoderGeneration(9, 3)
        entered = threading.Event()
        gate = threading.Event()
        decoder = ScriptedDecoder(decode_gate=gate, entered=entered)
        session = self.make_session(
            identity, decoder, max_queue_records=1).start()
        session.admit(packet(identity, 0))
        self.assertTrue(entered.wait(1))
        session.admit(packet(identity, SAMPLES_PER_AC3_FRAME))
        with self.assertRaisesRegex(BufferError, 'capacity exceeded'):
            session.admit(packet(identity, 2 * SAMPLES_PER_AC3_FRAME))
        gate.set()

        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.FAILED)
        self.assertIsInstance(session.failure, BufferError)
        self.assertIsNone(session.take_output())

    def test_decoder_output_from_another_generation_fails_closed(self):
        identity = DecoderGeneration(9, 3)
        stale_identity = DecoderGeneration(7, 3)
        stale_decoder = ScriptedDecoder(outputs=(decoded(stale_identity, 0),))
        stale_session = self.make_session(identity, stale_decoder).start()
        stale_session.admit(packet(identity, 0))
        stale_session.finish_input()
        self.assertTrue(stale_session.join(2))
        self.assertEqual(stale_session.state, DecodeSessionState.FAILED)
        self.assertIn('stale-generation', str(stale_session.failure))

    def test_input_regression_overlap_and_invalid_float_pcm_are_rejected(self):
        identity = DecoderGeneration(5, 2)
        decoder = ScriptedDecoder()
        session = self.make_session(identity, decoder).start()
        session.admit(packet(identity, 0, data=ac3_frame() + ac3_frame()))
        with self.assertRaisesRegex(ValueError, 'overlaps'):
            session.admit(packet(identity, SAMPLES_PER_AC3_FRAME))
        session.cancel()
        self.assertTrue(session.join(2))

        bad_pcm = bytearray(pcm_frame())
        struct.pack_into('<f', bad_pcm, 0, float('nan'))
        bad_decoder = ScriptedDecoder(outputs=(decoded(
            identity, 0, pcm=bytes(bad_pcm)),))
        bad_session = self.make_session(identity, bad_decoder).start()
        bad_session.admit(packet(identity, 0))
        bad_session.finish_input()
        self.assertTrue(bad_session.join(2))
        self.assertEqual(bad_session.state, DecodeSessionState.FAILED)
        self.assertIn('non-finite', str(bad_session.failure))

    def test_invalid_admission_or_empty_eof_revokes_the_generation(self):
        identity = DecoderGeneration(10, 1)
        decoder = ScriptedDecoder()
        session = self.make_session(
            identity, decoder, time_base_den=44_100).start()
        with self.assertRaisesRegex(ValueError, 'exact generation sample'):
            session.admit(packet(identity, 1, time_base_den=44_100))
        self.assertTrue(session.join(2))
        self.assertEqual(session.state, DecodeSessionState.FAILED)

        empty = self.make_session(identity, ScriptedDecoder()).start()
        with self.assertRaisesRegex(ValueError, 'empty decoder generation'):
            empty.finish_input()
        self.assertTrue(empty.join(2))
        self.assertEqual(empty.state, DecodeSessionState.FAILED)

    def test_decoder_pcm_format_count_and_time_base_are_strictly_validated(self):
        identity = DecoderGeneration(10, 2)
        malformed_frames = (
            decoded(identity, 0, sample_rate=44_100),
            decoded(identity, 0, channels=2),
            decoded(identity, 0, sample_count=0, pcm=b''),
            decoded(identity, 0, time_base_num=True),
        )
        for bad_frame in malformed_frames:
            with self.subTest(frame=bad_frame):
                decoder = ScriptedDecoder(outputs=(bad_frame,))
                session = self.make_session(identity, decoder).start()
                session.admit(packet(identity, 0))
                session.finish_input()
                self.assertTrue(session.join(2))
                self.assertEqual(session.state, DecodeSessionState.FAILED)
                self.assertIsNone(session.take_output())


if __name__ == '__main__':
    unittest.main()
