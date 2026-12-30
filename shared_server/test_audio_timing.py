import unittest

from audio_timing import ArrivalTiming, MappedPcmQueue, PtsPacketQueue, PtsTimeline
from scheduled_live_ticket import LiveStartBinding
from timestamped_decode_session import DecoderGeneration, MappedPcmBlock


class FixedStartQueueTests(unittest.TestCase):
    def test_first_nonzero_offset_retains_its_deadline(self):
        queue = PtsPacketQueue(1, 48_000, start_ns=100_000_000)
        self.assertEqual(queue.submit(1536, 10_000_000, b'pcm'), 132_000_000)
        self.assertIsNone(queue.pop_due(131_999_999))
        self.assertEqual(queue.pop_due(132_000_000), (1536, 132_000_000, b'pcm'))

    def test_late_first_block_revokes_instead_of_reanchoring(self):
        queue = PtsPacketQueue(1, 48_000, start_ns=100, max_lateness_ns=10)
        with self.assertRaisesRegex(RuntimeError, 'arrived too late'):
            queue.submit(0, 111, b'pcm')
        self.assertTrue(queue.revoked)
        self.assertEqual(queue.pending_bytes, 0)


class ArrivalTimingTests(unittest.TestCase):
    def test_relative_drift_and_snapshot(self):
        timing = ArrivalTiming(1, 48000)
        self.assertIsNone(timing.snapshot()['relative_arrival_error_ns'])
        self.assertEqual(timing.observe(100_000, 10**18), 0)
        self.assertEqual(timing.observe(101_536, 10**18 + 35_000_000), 3_000_000)
        self.assertEqual(timing.observe(103_072, 10**18 + 62_000_000), -2_000_000)
        self.assertEqual(timing.snapshot(), dict(packets=3, relative_arrival_error_ns=-2_000_000,
                                                 min_relative_arrival_error_ns=-2_000_000,
                                                 max_relative_arrival_error_ns=3_000_000))

    def test_invalid_is_transactional_and_duplicate_pts(self):
        timing = ArrivalTiming(1, 3)
        timing.observe(0, 0)
        self.assertEqual(timing.observe(1, 333_333_333), 0)
        before = timing.snapshot()
        for pts, arrival in ((0, 333_333_334), (2, 1), (-(1 << 63), 1), (True, 1)):
            with self.assertRaises(ValueError):
                timing.observe(pts, arrival)
            self.assertEqual(timing.snapshot(), before)
        self.assertEqual(timing.observe(1, 333_333_334), 1)

    def test_time_base_validation_and_new_generation(self):
        for num, den in ((0, 1), (1, 0), (True, 1), (1, 1_000_000_001)):
            with self.assertRaises(ValueError):
                ArrivalTiming(num, den)
        old, new = ArrivalTiming(1, 1000), ArrivalTiming(1, 1000)
        old.observe(100, 200)
        self.assertEqual(new.observe(0, 300), 0)
        self.assertEqual(new.snapshot()['packets'], 1)


class PtsTimelineTests(unittest.TestCase):
    def test_maps_pts_to_monotonic_deadline_with_integer_rounding(self):
        timeline = PtsTimeline(1, 48_000, 100_000, 10**18)
        self.assertEqual(timeline.deadline_ns(100_000), 10**18)
        self.assertEqual(timeline.deadline_ns(101_536), 10**18 + 32_000_000)
        self.assertEqual(timeline.deadline_ns(101_537), 10**18 + 32_020_833)

    def test_separate_anchor_restarts_timeline_after_seek(self):
        before = PtsTimeline(1, 1000, 50_000, 5_000_000_000)
        after = PtsTimeline(1, 1000, 12_000, 9_000_000_000)
        self.assertEqual(before.deadline_ns(51_000), 6_000_000_000)
        self.assertEqual(after.deadline_ns(12_500), 9_500_000_000)

    def test_invalid_or_preroll_pts_is_rejected(self):
        timeline = PtsTimeline(1, 1000, 10, 100)
        for pts in (9, -(1 << 63), True):
            with self.assertRaises(ValueError):
                timeline.deadline_ns(pts)
        for args in ((0, 1, 0, 0), (1, 0, 0, 0), (1, 1, -(1 << 63), 0), (1, 1, 0, -1)):
            with self.assertRaises(ValueError):
                PtsTimeline(*args)


class PtsPacketQueueTests(unittest.TestCase):
    def test_first_arrival_anchor_due_order_and_byte_release(self):
        queue = PtsPacketQueue(1, 48_000, lead_ns=100, max_lateness_ns=10,
                               capacity=2, byte_capacity=8)
        self.assertEqual(queue.submit(1000, 500, b'ab'), 600)
        self.assertEqual(queue.submit(1480, 510, b'cde'), 10_000_600)
        self.assertEqual(queue.pop_due(599), None)
        self.assertEqual(queue.pop_due(600), (1000, 600, b'ab'))
        self.assertEqual(queue.pending_bytes, 3)
        self.assertEqual(queue.pop_due(10_000_600), (1480, 10_000_600, b'cde'))
        self.assertEqual(queue.pending_bytes, 0)

    def test_late_packet_revokes_and_drops_pending(self):
        queue = PtsPacketQueue(1, 1000, lead_ns=100, max_lateness_ns=5)
        queue.submit(0, 0, b'pending')
        with self.assertRaisesRegex(RuntimeError, 'too late'):
            queue.submit(100, 200_000_000, b'late')
        self.assertTrue(queue.revoked)
        self.assertEqual(queue.pending_bytes, 0)
        with self.assertRaisesRegex(RuntimeError, 'revoked'):
            queue.submit(101, 200_000_001, b'next')

    def test_pts_regression_and_capacity_overflow_revoke(self):
        queue = PtsPacketQueue(1, 1000, capacity=2, byte_capacity=4)
        queue.submit(0, 0, b'ab')
        with self.assertRaisesRegex(RuntimeError, 'regressed'):
            queue.submit(-1, 1, b'c')
        self.assertFalse(queue.pending)

        queue = PtsPacketQueue(1, 1000, capacity=1, byte_capacity=2)
        queue.submit(0, 0, b'ab')
        with self.assertRaisesRegex(RuntimeError, 'overflow'):
            queue.submit(1, 1, b'c')
        self.assertTrue(queue.revoked)
        self.assertEqual(queue.pending_bytes, 0)

    def test_submission_lateness_boundary_and_stale_backlog(self):
        queue = PtsPacketQueue(1, 1000, lead_ns=100, max_lateness_ns=5)
        queue.submit(0, 0, b'a')
        queue.submit(1, 0, b'b')
        queue.submit(2, 0, b'c')
        self.assertEqual(queue.pop_due(105), (0, 100, b'a'))
        with self.assertRaisesRegex(RuntimeError, 'missed submission deadline'):
            queue.pop_due(1_000_106)
        self.assertTrue(queue.revoked)
        self.assertEqual(queue.pending_bytes, 0)
        self.assertIsNone(queue.pop_due(2_000_100))

    def test_arrival_clock_regression_revokes_but_equal_time_is_valid(self):
        queue = PtsPacketQueue(1, 1000, lead_ns=100)
        queue.submit(10, 50, b'a')
        queue.submit(10, 50, b'b')
        with self.assertRaisesRegex(RuntimeError, 'arrival clock regressed'):
            queue.submit(11, 49, b'c')
        self.assertTrue(queue.revoked)
        self.assertFalse(queue.pending)
        self.assertEqual(queue.pending_bytes, 0)

    def test_scheduler_clock_regression_revokes_and_equal_sample_is_valid(self):
        queue = PtsPacketQueue(1, 1000, lead_ns=100)
        queue.submit(10, 50, b'a')
        self.assertIsNone(queue.pop_due(100))
        self.assertIsNone(queue.pop_due(100))
        with self.assertRaisesRegex(RuntimeError, 'scheduler clock regressed'):
            queue.pop_due(99)
        self.assertTrue(queue.revoked)
        self.assertFalse(queue.pending)
        self.assertEqual(queue.pending_bytes, 0)

    def test_pts_span_query_is_explicit_and_rejects_invalid_values(self):
        queue = PtsPacketQueue(1, 1000, lead_ns=100)
        self.assertFalse(queue.pts_span_covers(0, 0))
        queue.submit(0, 0, b'a')
        self.assertFalse(queue.pts_span_covers(0, 1))
        queue.submit(1000, 0, b'b')
        self.assertTrue(queue.pts_span_covers(0, 1_000_000_000))
        self.assertFalse(queue.pts_span_covers(0, 1_000_000_001))
        self.assertFalse(queue.pts_span_covers(1_000_000_000, 0))
        for now, span in ((True, 0), (0, True), (-1, 0), (0, -1)):
            with self.subTest(now=now, span=span):
                with self.assertRaises(ValueError):
                    queue.pts_span_covers(now, span)

    def test_clear_fences_old_epoch_and_validation_is_transactional(self):
        queue = PtsPacketQueue(1, 1000)
        with self.assertRaises(ValueError):
            queue.submit(0, 0, bytearray(b'x'))
        self.assertIsNone(queue.anchor)
        queue.submit(10, 10, b'x')
        queue.clear()
        self.assertEqual(queue.pending_bytes, 0)
        self.assertIsNone(queue.pop_due(10**9))
        with self.assertRaisesRegex(RuntimeError, 'revoked'):
            queue.submit(11, 11, b'y')

        next_generation = PtsPacketQueue(1, 1000)
        self.assertEqual(next_generation.submit(11, 20, b'z'), 100_000_020)
        self.assertEqual(next_generation.pop_due(100_000_020),
                         (11, 100_000_020, b'z'))


class MappedPcmQueueTests(unittest.TestCase):
    @staticmethod
    def make_block(identity, sample_offset, sample_count, *, pts=None):
        return MappedPcmBlock(
            identity=identity,
            sample_offset=sample_offset,
            sample_count=sample_count,
            pcm_f32le=bytes(sample_count * 6 * 4),
            decoder_pts=sample_offset if pts is None else pts,
            decoder_time_base_num=1,
            decoder_time_base_den=48_000,
        )

    def test_sample_offsets_map_to_fixed_start_deadline(self):
        identity = DecoderGeneration(7, 3)
        queue = MappedPcmQueue(identity, start_sample_offset=0,
                               start_ns=1_000_000_000, max_lateness_ns=10)
        first = self.make_block(identity, 0, 1536)
        second = self.make_block(identity, 1536, 1536)
        self.assertEqual(queue.submit(first, 900_000_000), 1_000_000_000)
        self.assertEqual(queue.submit(second, 900_000_001), 1_032_000_000)
        self.assertIsNone(queue.pop_due(999_999_999))
        self.assertEqual(queue.pop_due(1_000_000_000).sample_offset, 0)
        next_block = queue.pop_due(1_032_000_000)
        self.assertEqual((next_block.sample_offset, next_block.deadline_ns),
                         (1536, 1_032_000_000))
        self.assertEqual(queue.pending_bytes, 0)

    def test_preroll_before_seek_origin_is_discarded_and_crossing_block_trimmed(self):
        identity = DecoderGeneration(2, 9)
        queue = MappedPcmQueue(identity, start_sample_offset=4800,
                               start_ns=5_000_000_000)
        self.assertIsNone(queue.submit(self.make_block(identity, 0, 1536), 0))
        crossing = self.make_block(identity, 1536, 4608)
        self.assertEqual(queue.submit(crossing, 1), 5_000_000_000)
        trimmed = queue.pop_due(5_000_000_000)
        self.assertEqual((trimmed.sample_offset, trimmed.sample_count), (4800, 1344))
        self.assertEqual(len(trimmed.pcm_f32le), 1344 * 6 * 4)

    def test_gap_or_overlap_revokes_and_discards_pending_pcm(self):
        identity = DecoderGeneration(1, 1)
        for next_offset in (5, 3):
            with self.subTest(next_offset=next_offset):
                queue = MappedPcmQueue(identity, start_sample_offset=0,
                                       start_ns=1000, max_lateness_ns=10_000_000)
                queue.submit(self.make_block(identity, 0, 4), 0)
                with self.assertRaisesRegex(RuntimeError, 'gap or overlap'):
                    queue.submit(self.make_block(identity, next_offset, 2), 1)
                self.assertTrue(queue.revoked)
                self.assertEqual((len(queue.pending), queue.pending_bytes), (0, 0))

    def test_stale_generation_late_arrival_and_capacity_fail_closed(self):
        identity = DecoderGeneration(3, 5)
        stale = DecoderGeneration(3, 6)
        queue = MappedPcmQueue(identity, start_sample_offset=0,
                               start_ns=100, max_lateness_ns=10)
        queue.submit(self.make_block(identity, 0, 1), 0)
        with self.assertRaisesRegex(RuntimeError, 'stale mapped PCM'):
            queue.submit(self.make_block(stale, 1, 1), 1)
        self.assertEqual(queue.pending_bytes, 0)

        late = MappedPcmQueue(identity, start_sample_offset=0,
                              start_ns=100, max_lateness_ns=10)
        with self.assertRaisesRegex(RuntimeError, 'arrived too late'):
            late.submit(self.make_block(identity, 0, 1), 111)
        self.assertTrue(late.revoked)

        full = MappedPcmQueue(identity, start_sample_offset=0,
                              start_ns=100, capacity=1, byte_capacity=24)
        full.submit(self.make_block(identity, 0, 1), 0)
        with self.assertRaisesRegex(RuntimeError, 'queue overflow'):
            full.submit(self.make_block(identity, 1, 1), 1)
        self.assertEqual((full.pending_bytes, len(full.pending)), (0, 0))

    def test_clock_regression_and_explicit_clear_revoke_the_generation(self):
        identity = DecoderGeneration(9, 2)
        queue = MappedPcmQueue(identity, start_sample_offset=0, start_ns=2000)
        queue.submit(self.make_block(identity, 0, 1), 0)
        self.assertIsNone(queue.pop_due(1000))
        with self.assertRaisesRegex(RuntimeError, 'clock regressed'):
            queue.pop_due(999)
        self.assertTrue(queue.revoked)

        observed = MappedPcmQueue(identity, start_sample_offset=0, start_ns=2000)
        observed.submit(self.make_block(identity, 0, 1), 0)
        self.assertEqual(observed.pop_due(2000).sample_offset, 0)
        with self.assertRaisesRegex(RuntimeError, 'precedes scheduler observation'):
            observed.submit(self.make_block(identity, 1, 1), 1999)
        self.assertTrue(observed.revoked)

        next_generation = MappedPcmQueue(identity, start_sample_offset=0, start_ns=1000)
        next_generation.submit(self.make_block(identity, 0, 1), 0)
        next_generation.clear()
        self.assertEqual((next_generation.pending_bytes, len(next_generation.pending)), (0, 0))
        with self.assertRaisesRegex(RuntimeError, 'revoked'):
            next_generation.submit(self.make_block(identity, 1, 1), 1)

    @staticmethod
    def binding(route_epoch=7):
        return LiveStartBinding(
            clock_domain_id='a' * 32,
            route_epoch=route_epoch,
            route_session='route-session',
            state_revision=12,
            media_id='media-id',
            media_generation=3,
            stream_index=2,
            roster_generation=4,
            participants=frozenset(('headset-a', 'headset-b')),
        )

    def test_priming_evidence_covers_bound_contiguous_queue_before_deadline(self):
        identity = DecoderGeneration(7, 3)
        binding = self.binding()
        queue = MappedPcmQueue(
            identity, start_sample_offset=0, start_ns=1_000_000,
            pipeline_binding=binding)
        queue.submit(self.make_block(identity, 0, 1536), 900_000)
        queue.submit(self.make_block(identity, 1536, 768), 900_001)

        evidence = queue.priming_evidence(950_000)

        self.assertEqual(evidence.pipeline_binding, binding)
        self.assertEqual(evidence.decoder_identity, identity)
        self.assertEqual((evidence.start_ns, evidence.observed_ns), (1_000_000, 950_000))
        self.assertEqual((evidence.queued_samples, evidence.queued_bytes,
                          evidence.queued_blocks), (2304, 2304 * 24, 2))
        with self.assertRaisesRegex(ValueError, 'priming evidence'):
            evidence.__class__(
                pipeline_binding=binding,
                decoder_identity=object(),
                start_sample_offset=0,
                start_ns=1_000_000,
                observed_ns=950_000,
                queued_samples=1536,
                queued_bytes=1536 * 24,
                queued_blocks=1,
            )

    def test_priming_evidence_requires_a_bound_live_route_and_future_deadline(self):
        identity = DecoderGeneration(7, 3)
        ordinary = MappedPcmQueue(identity, start_sample_offset=0, start_ns=1000)
        ordinary.submit(self.make_block(identity, 0, 1), 10)
        self.assertIsNone(ordinary.priming_evidence(20))

        bound = MappedPcmQueue(
            identity, start_sample_offset=0, start_ns=1000,
            pipeline_binding=self.binding())
        bound.submit(self.make_block(identity, 0, 1), 10)
        self.assertIsNone(bound.priming_evidence(1000))
        self.assertIsNone(bound.priming_evidence(1001))

    def test_priming_evidence_rejects_mismatched_route_and_tampered_prefix(self):
        identity = DecoderGeneration(7, 3)
        with self.assertRaisesRegex(ValueError, 'pipeline binding'):
            MappedPcmQueue(
                identity, start_sample_offset=0, start_ns=1000,
                pipeline_binding=self.binding(route_epoch=8))

        queue = MappedPcmQueue(
            identity, start_sample_offset=0, start_ns=1000,
            pipeline_binding=self.binding())
        queue.submit(self.make_block(identity, 0, 2), 10)
        queue.pending[0] = queue.pending[0].__class__(
            queue.identity, 1, 1, bytes(24), 1000)
        with self.assertRaisesRegex(RuntimeError, 'not contiguous'):
            queue.priming_evidence(20)
        self.assertTrue(queue.revoked)
        self.assertEqual((len(queue.pending), queue.pending_bytes), (0, 0))


if __name__ == '__main__':
    unittest.main()
