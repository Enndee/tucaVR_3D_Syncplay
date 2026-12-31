import threading
import unittest

from audio_timing import MappedPcmQueue
from scheduled_live_ticket import (
    LiveStartBinding,
    LiveStartPhase,
    LiveStartTicket,
)
from ticketed_media_timeline import make_live_start_sample_offset_provider
from timestamped_decode_session import DecoderGeneration, MappedPcmBlock


class _PreparingLedger:
    def phase(self, ticket):
        return LiveStartPhase.PREPARING


class _PausedState:
    def __init__(self, ticket, position):
        self.lock = threading.RLock()
        self._live_start_ticket = ticket
        self._live_start_ticket_ledger = _PreparingLedger()
        self.playing = False
        self.position = position
        self.binding = ticket.binding

    def _live_start_binding_locked(self):
        return self.binding

    def _live_start_clock_ns(self):
        return 2_000_000_000


class TicketedMediaTimelineTests(unittest.TestCase):
    def setUp(self):
        self.binding = LiveStartBinding(
            clock_domain_id='a' * 32,
            route_epoch=12,
            route_session='test-route',
            state_revision=4,
            media_id='b' * 64,
            media_generation=7,
            stream_index=1,
            roster_generation=2,
            participants=frozenset(('headset-a', 'headset-b')),
        )
        self.ticket = LiveStartTicket(generation=3, binding=self.binding)
        self.state = _PausedState(self.ticket, 0.0)
        self.route = type('Route', (), {
            'state': self.state,
            'binding': (12, 'route-kind', 'test-route', 'b' * 64, 4),
        })()
        self.identity = DecoderGeneration(route_epoch=12, generation=5)

    def sample_offset(self, *, position, origin_pts, presentation_lead_ns):
        self.state.position = position
        provider = make_live_start_sample_offset_provider(presentation_lead_ns)
        return provider(
            self.route,
            self.state,
            self.ticket,
            self.identity,
            origin_pts=origin_pts,
            time_base_num=1,
            time_base_den=48_000,
        )

    def test_wall_clock_presentation_lead_does_not_advance_media_position(self):
        self.assertEqual(self.sample_offset(
            position=0.0,
            origin_pts=0,
            presentation_lead_ns=1_000_000_000,
        ), 0)

    def test_sample_offset_maps_from_first_packet_to_paused_movie_position(self):
        self.assertEqual(self.sample_offset(
            position=10.0,
            origin_pts=9 * 48_000,
            presentation_lead_ns=1_500_000_000,
        ), 48_000)

    def test_source_origin_after_paused_position_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'source PTS begins after'):
            self.sample_offset(
                position=0.0,
                origin_pts=48_000,
                presentation_lead_ns=1_000_000_000,
            )

    def test_exact_seek_landing_at_nonzero_position_maps_to_zero_offset(self):
        self.assertEqual(self.sample_offset(
            position=12.5,
            origin_pts=12 * 48_000 + 24_000,
            presentation_lead_ns=1_000_000_000,
        ), 0)

    def test_small_container_or_frame_quantization_offset_maps_to_zero(self):
        # e.g. Avengers.Endgame.mkv AC-3 starts at +13 ms (624 samples) after 0.0 s,
        # and post-seek AC-3 frames can land up to 32 ms after target_seconds.
        self.assertEqual(self.sample_offset(
            position=0.0,
            origin_pts=624,
            presentation_lead_ns=1_000_000_000,
        ), 0)
        self.assertEqual(self.sample_offset(
            position=12.5,
            origin_pts=12 * 48_000 + 24_001,
            presentation_lead_ns=1_000_000_000,
        ), 0)

    def test_late_first_packet_beyond_jitter_window_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'source PTS begins after'):
            self.sample_offset(
                position=12.5,
                origin_pts=12 * 48_000 + 24_000 + 4_801,
                presentation_lead_ns=1_000_000_000,
            )

    def test_preroll_before_nonzero_position_trims_to_requested_sample(self):
        offset = self.sample_offset(
            position=10.0,
            origin_pts=10 * 48_000 - 512,
            presentation_lead_ns=1_000_000_000,
        )
        self.assertEqual(offset, 512)
        start_ns = 3_000_000_000
        queue = MappedPcmQueue(
            self.identity,
            start_sample_offset=offset,
            start_ns=start_ns,
        )
        preroll_block = MappedPcmBlock(
            identity=self.identity,
            sample_offset=0,
            sample_count=1_536,
            pcm_f32le=(b'\x01' * (512 * 24)) + (b'\x02' * (1_024 * 24)),
            decoder_pts=10 * 48_000 - 512,
            decoder_time_base_num=1,
            decoder_time_base_den=48_000,
        )
        deadline_ns = queue.submit(preroll_block, arrival_ns=2_000_000_000)
        self.assertEqual(deadline_ns, start_ns)
        self.assertEqual(len(queue.pending), 1)
        queued = queue.pending[0]
        self.assertEqual(queued.sample_offset, offset)
        self.assertEqual(queued.sample_count, 1_024)
        self.assertEqual(queued.deadline_ns, start_ns)
        self.assertEqual(queued.pcm_f32le, b'\x02' * (1_024 * 24))

    def test_stale_ticket_generation_fails_closed(self):
        stale_ticket = LiveStartTicket(generation=2, binding=self.binding)
        provider = make_live_start_sample_offset_provider(1_000_000_000)
        with self.assertRaisesRegex(RuntimeError, 'no longer preparing'):
            provider(
                self.route,
                self.state,
                stale_ticket,
                self.identity,
                origin_pts=0,
                time_base_num=1,
                time_base_den=48_000,
            )

    def test_non_preparing_ticket_phase_fails_closed(self):
        class _ReleasedLedger:
            def phase(self, _ticket):
                return LiveStartPhase.RELEASED

        self.state._live_start_ticket_ledger = _ReleasedLedger()
        provider = make_live_start_sample_offset_provider(1_000_000_000)
        with self.assertRaisesRegex(RuntimeError, 'no longer preparing'):
            provider(
                self.route,
                self.state,
                self.ticket,
                self.identity,
                origin_pts=0,
                time_base_num=1,
                time_base_den=48_000,
            )


if __name__ == '__main__':
    unittest.main()
