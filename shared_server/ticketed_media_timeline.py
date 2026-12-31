"""Map a live-start deadline onto the sender's AC-3 sample timeline.

This provider relies on the same media-time domain used by the Android sender:
the sender compares packet PTS in seconds directly with the native master clock.
The host verifies the route's selected-media ticket, but the current TQA2 sender
handshake does not identify its source media or stream index. This mapper does
not qualify device clocks, decoder, output endpoint, packet freshness, or
acoustic presentation.
"""

from fractions import Fraction
import math

from audio_timing import MAX_MONOTONIC_NS
from scheduled_live_ticket import LiveStartPhase, LiveStartTicket
from timestamped_decode_session import DecoderGeneration


SAMPLE_RATE = 48_000
MAX_I64 = (1 << 63) - 1
MAX_TIME_BASE_COMPONENT = 1_000_000_000
# Real containers and post-seek AC-3 frame boundaries commonly start 1–32 ms
# (or a few frames) after the paused target timestamp. Tolerate small startup
# jitter by playing from the first received frame (offset 0), while still
# failing closed on genuinely late streams (>100 ms).
MAX_LATE_ORIGIN_SAMPLES = SAMPLE_RATE // 10


def _round_nonnegative_fraction(value):
    if not isinstance(value, Fraction) or value < 0:
        raise ValueError('nonnegative rational sample position required')
    quotient, remainder = divmod(value.numerator, value.denominator)
    return quotient + (1 if remainder * 2 >= value.denominator else 0)


def make_live_start_sample_offset_provider(presentation_lead_ns):
    """Return the standard exact-ticket source-to-sample mapping callback.

    The route ticket is prepared while State is paused at its selected movie
    position. The PCM queue's presentation deadline is ``presentation_lead_ns``
    later in wall-clock time, but the client also starts the movie at the paused
    position at that exact deadline. The source sample offset must therefore map
    to the paused media position; adding the wall-clock lead to media time would
    make server audio start ahead of video. The lead gives the sender and decoder
    time to prime PCM before presentation. The rational PTS delta is rounded to
    the nearest sample. A late origin or stale ticket fails closed.

    Pass the returned callback as ``start_sample_offset_provider`` to
    ``build_ticketed_live_pcm_pipeline``. This function performs no probing,
    decoding, network, or output-device work.
    """
    if (type(presentation_lead_ns) is not int or
            not 0 < presentation_lead_ns <= MAX_MONOTONIC_NS):
        raise ValueError('positive presentation lead required')

    def provider(route, state, ticket, identity, origin_pts,
                 time_base_num, time_base_den):
        if not isinstance(ticket, LiveStartTicket):
            raise ValueError('live start ticket required')
        if (not isinstance(identity, DecoderGeneration) or
                identity.route_epoch != ticket.binding.route_epoch or
                identity.generation <= 0):
            raise ValueError('decoder identity does not match live ticket')
        if (type(origin_pts) is not int or not -(1 << 63) <= origin_pts <= MAX_I64 or
                type(time_base_num) is not int or
                not 1 <= time_base_num <= MAX_TIME_BASE_COMPONENT or
                type(time_base_den) is not int or
                not 1 <= time_base_den <= MAX_TIME_BASE_COMPONENT):
            raise ValueError('invalid source PTS or time base')
        if getattr(route, 'state', None) is not state:
            raise RuntimeError('live route is not bound to the current State')

        with state.lock:
            if (state._live_start_ticket is not ticket or
                    state._live_start_ticket_ledger.phase(ticket) is not
                    LiveStartPhase.PREPARING or state.playing):
                raise RuntimeError('live start ticket is no longer preparing')
            if state._live_start_binding_locked() != ticket.binding:
                raise RuntimeError('live start ticket binding is stale')
            position = state.position
            now_ns = state._live_start_clock_ns()
            route_binding = getattr(route, 'binding', None)

        if (type(position) not in (int, float) or
                not math.isfinite(position) or position < 0):
            raise ValueError('invalid paused movie position')
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS or
                presentation_lead_ns > MAX_MONOTONIC_NS - now_ns):
            raise RuntimeError('live start presentation deadline is unavailable')
        binding = ticket.binding
        if (not isinstance(route_binding, tuple) or len(route_binding) != 5 or
                (route_binding[0], route_binding[2], route_binding[3], route_binding[4]) !=
                (binding.route_epoch, binding.route_session, binding.media_id,
                 binding.state_revision)):
            raise RuntimeError('live route does not match the preparing ticket')

        target_seconds = Fraction(position)
        target_sample = _round_nonnegative_fraction(target_seconds * SAMPLE_RATE)
        if target_sample > MAX_I64:
            raise ValueError('presentation sample position exceeds signed 64-bit range')

        origin_seconds = Fraction(origin_pts * time_base_num, time_base_den)
        relative_sample = (target_seconds - origin_seconds) * SAMPLE_RATE
        if relative_sample < 0:
            if -relative_sample <= MAX_LATE_ORIGIN_SAMPLES:
                return 0
            raise ValueError('source PTS begins after the scheduled sample origin')
        sample_offset = _round_nonnegative_fraction(relative_sample)
        if sample_offset > MAX_I64:
            raise ValueError('scheduled sample offset exceeds signed 64-bit range')
        return sample_offset

    return provider


__all__ = ['make_live_start_sample_offset_provider']
