"""Bounded diagnostics for packet arrival relative to media PTS, not a scheduler.

The caller must reset this object on every stream generation/seek. Arrival times
must come from one local monotonic clock, sampled after a complete packet arrives.
Results say nothing about network one-way latency, decoder buffering, device
playout, or A/V synchronization. PTS is media time, not a local clock epoch.
"""

import collections
from dataclasses import dataclass
import re

MAX_MONOTONIC_NS = (1 << 63) - 1


def _checked_monotonic_ns(value, name='monotonic timestamp'):
    if type(value) is not int or not 0 <= value <= MAX_MONOTONIC_NS:
        raise ValueError(f'invalid {name}')
    return value


def _deadline_after(anchor_ns, elapsed_ns):
    _checked_monotonic_ns(anchor_ns, 'deadline anchor')
    if type(elapsed_ns) is not int or elapsed_ns < 0:
        raise ValueError('invalid monotonic deadline interval')
    deadline_ns = anchor_ns + elapsed_ns
    if deadline_ns > MAX_MONOTONIC_NS:
        raise ValueError('monotonic deadline exceeds signed 64-bit range')
    return deadline_ns


class PtsTimeline:
    """Map media PTS to an explicitly anchored local monotonic timeline.

    This is a pure host-side mapping primitive, not a packet scheduler. The
    caller supplies the anchor and decides when/how to submit audio. Create a
    fresh instance for every stream generation or discontinuity.
    """

    def __init__(self, time_base_num, time_base_den, anchor_pts, anchor_ns):
        if any(type(v) is not int or not 1 <= v <= 1_000_000_000
               for v in (time_base_num, time_base_den)):
            raise ValueError('invalid time base')
        if (type(anchor_pts) is not int or anchor_pts == -(1 << 63)):
            raise ValueError('invalid anchor')
        _checked_monotonic_ns(anchor_ns, 'timeline anchor')
        self.num, self.den = time_base_num, time_base_den
        self.anchor_pts, self.anchor_ns = anchor_pts, anchor_ns

    def deadline_ns(self, pts):
        """Return the monotonic deadline for PTS; reject preroll before anchor."""
        if type(pts) is not int or pts == -(1 << 63) or pts < self.anchor_pts:
            raise ValueError('PTS precedes timeline anchor or is unknown')
        elapsed_ns = (pts - self.anchor_pts) * self.num * 1_000_000_000 // self.den
        return _deadline_after(self.anchor_ns, elapsed_ns)


class PtsPacketQueue:
    """Bounded, deterministic PTS admission queue for host-side scheduler tests.

    Unless an explicit local start is supplied, the first admitted packet anchors
    to ``arrival_ns + lead_ns``. An explicit start anchors sample offset zero.
    Packets are retained with their deadlines until ``pop_due(now_ns)``; no thread, device,
    or wall-clock sleep is used. A late packet or capacity overflow revokes the
    queue and drops all pending payloads. This is a scheduling primitive, not a
    server/device clock mapping or a guarantee of endpoint presentation.
    """

    def __init__(self, time_base_num, time_base_den, *, lead_ns=100_000_000,
                 max_lateness_ns=50_000_000, capacity=32,
                 byte_capacity=1_048_576, start_ns=None):
        if any(type(value) is not int or not 0 <= value <= MAX_MONOTONIC_NS
               for value in (lead_ns, max_lateness_ns)):
            raise ValueError('invalid scheduling interval')
        if (type(capacity) is not int or not 1 <= capacity <= 256 or
                type(byte_capacity) is not int or not 1 <= byte_capacity <= 8 * 1024 * 1024):
            raise ValueError('invalid scheduling capacity')
        if type(time_base_num) is not int or type(time_base_den) is not int:
            raise ValueError('invalid time base')
        if not 1 <= time_base_num <= 1_000_000_000 or not 1 <= time_base_den <= 1_000_000_000:
            raise ValueError('invalid time base')
        self.num, self.den = time_base_num, time_base_den
        self.lead_ns, self.max_lateness_ns = lead_ns, max_lateness_ns
        self.capacity, self.byte_capacity = capacity, byte_capacity
        self.anchor = (None if start_ns is None else
                       PtsTimeline(time_base_num, time_base_den, 0, start_ns))
        self.last_pts = None
        self.last_arrival_ns = None
        self.last_now_ns = None
        self.pending = collections.deque()
        self.pending_bytes = 0
        self.revoked = False
        self.error = None

    def _revoke(self, reason):
        self.revoked = True
        self.error = reason
        self.pending.clear()
        self.pending_bytes = 0
        raise RuntimeError(reason)

    def submit(self, pts, arrival_ns, payload):
        """Admit bytes at an explicit local arrival time; return deadline ns."""
        if self.revoked:
            raise RuntimeError('PTS packet queue revoked')
        if (type(pts) is not int or pts == -(1 << 63) or
                not isinstance(payload, bytes) or not payload):
            raise ValueError('invalid scheduled packet')
        _checked_monotonic_ns(arrival_ns, 'packet arrival time')
        if self.last_arrival_ns is not None and arrival_ns < self.last_arrival_ns:
            self._revoke('arrival clock regressed')
        if self.last_pts is not None and pts < self.last_pts:
            self._revoke('PTS regressed')
        if self.anchor is None:
            self.anchor = PtsTimeline(self.num, self.den, pts,
                                      arrival_ns + self.lead_ns)
        elif pts < self.anchor.anchor_pts:
            self._revoke('PTS precedes timeline anchor')
        deadline_ns = self.anchor.deadline_ns(pts)
        if (arrival_ns > deadline_ns and
                arrival_ns - deadline_ns > self.max_lateness_ns):
            self._revoke('packet arrived too late')
        if len(self.pending) >= self.capacity or len(payload) > self.byte_capacity - self.pending_bytes:
            self._revoke('PTS packet queue overflow')
        self.pending.append((pts, deadline_ns, payload))
        self.pending_bytes += len(payload)
        self.last_pts = pts
        self.last_arrival_ns = arrival_ns
        return deadline_ns

    def pop_due(self, now_ns):
        """Pop one due ``(pts, deadline_ns, payload)`` packet, else return None."""
        _checked_monotonic_ns(now_ns, 'scheduler time')
        if self.last_now_ns is not None and now_ns < self.last_now_ns:
            self._revoke('scheduler clock regressed')
        self.last_now_ns = now_ns
        if self.revoked or not self.pending or self.pending[0][1] > now_ns:
            return None
        if now_ns - self.pending[0][1] > self.max_lateness_ns:
            self._revoke('queued packet missed submission deadline')
        packet = self.pending.popleft()
        self.pending_bytes -= len(packet[2])
        return packet

    def pts_span_covers(self, now_ns, required_span_ns):
        """Check pending PTS-start span only; this is not audio-duration readiness."""
        if (type(now_ns) is not int or
                not 0 <= now_ns <= MAX_MONOTONIC_NS or
                type(required_span_ns) is not int or
                not 0 <= required_span_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid PTS span interval')
        if self.last_now_ns is not None and now_ns < self.last_now_ns:
            self._revoke('scheduler clock regressed')
        self.last_now_ns = now_ns
        if self.revoked or not self.pending:
            return False
        first_deadline_ns = self.pending[0][1]
        if first_deadline_ns < now_ns:
            return False
        horizon_ns = self.pending[-1][1] - first_deadline_ns
        return horizon_ns >= required_span_ns

    def clear(self):
        """Drop pending packets at a seek/cancel boundary; require a new queue."""
        self.pending.clear()
        self.pending_bytes = 0
        self.revoked = True
        self.error = 'PTS packet queue cleared'


@dataclass(frozen=True)
class ScheduledPcmBlock:
    """One generation-bound PCM range and its local monotonic submit deadline."""

    identity: object
    sample_offset: int
    sample_count: int
    pcm_f32le: bytes
    deadline_ns: int


@dataclass(frozen=True)
class MappedPcmPrimingEvidence:
    """Snapshot of contiguous scheduled PCM queued for one immutable live binding."""

    pipeline_binding: object
    decoder_identity: object
    start_sample_offset: int
    start_ns: int
    observed_ns: int
    queued_samples: int
    queued_bytes: int
    queued_blocks: int

    def __post_init__(self):
        binding = self.pipeline_binding
        identity = self.decoder_identity
        binding_params = getattr(type(binding), '__dataclass_params__', None)
        clock_domain_id = getattr(binding, 'clock_domain_id', None)
        binding_route_epoch = getattr(binding, 'route_epoch', None)
        identity_route_epoch = getattr(identity, 'route_epoch', None)
        identity_generation = getattr(identity, 'generation', None)
        participants = getattr(binding, 'participants', None)
        if (binding_params is None or not binding_params.frozen or
                not isinstance(clock_domain_id, str) or
                not re.fullmatch(r'[0-9a-f]{32}', clock_domain_id) or
                type(binding_route_epoch) is not int or binding_route_epoch <= 0 or
                type(identity_route_epoch) is not int or
                identity_route_epoch != binding_route_epoch or
                type(identity_generation) is not int or identity_generation <= 0 or
                not isinstance(getattr(binding, 'route_session', None), str) or
                not getattr(binding, 'route_session', '') or
                not isinstance(getattr(binding, 'media_id', None), str) or
                not getattr(binding, 'media_id', '') or
                type(getattr(binding, 'media_generation', None)) is not int or
                getattr(binding, 'media_generation', -1) < 0 or
                type(getattr(binding, 'stream_index', None)) is not int or
                getattr(binding, 'stream_index', -1) < 0 or
                type(getattr(binding, 'state_revision', None)) is not int or
                getattr(binding, 'state_revision', 0) <= 0 or
                type(getattr(binding, 'roster_generation', None)) is not int or
                getattr(binding, 'roster_generation', -1) < 0 or
                not isinstance(participants, frozenset) or len(participants) < 1 or
                any(not isinstance(item, str) or not item for item in participants) or
                type(self.start_sample_offset) is not int or
                not 0 <= self.start_sample_offset <= MAX_MONOTONIC_NS or
                type(self.start_ns) is not int or
                not 0 <= self.start_ns <= MAX_MONOTONIC_NS or
                type(self.observed_ns) is not int or
                not 0 <= self.observed_ns <= MAX_MONOTONIC_NS or
                self.observed_ns >= self.start_ns or
                type(self.queued_samples) is not int or self.queued_samples <= 0 or
                type(self.queued_bytes) is not int or
                self.queued_bytes != self.queued_samples * MappedPcmQueue.BYTES_PER_SAMPLE_FRAME or
                type(self.queued_blocks) is not int or self.queued_blocks <= 0):
            raise ValueError('invalid mapped PCM priming evidence')


class MappedPcmQueue:
    """Bounded sample-clock scheduler for timestamp-mapped 5.1 float PCM.

    The producer supplies decoder-authored blocks and a server-local monotonic
    arrival time. Sample offsets map to a fixed start sample/deadline. Gaps,
    overlaps, stale generations, overflow, or missed deadlines revoke the whole
    generation and discard queued PCM. This object is a single-owner host seam;
    it is not thread-safe, callback-safe, or evidence of device presentation.
    """

    SAMPLE_RATE = 48_000
    CHANNELS = 6
    BYTES_PER_SAMPLE_FRAME = CHANNELS * 4
    UNKNOWN_TS = -(1 << 63)

    def __init__(self, identity, *, start_sample_offset, start_ns,
                 pipeline_binding=None,
                 max_lateness_ns=50_000_000, capacity=16,
                 byte_capacity=1_048_576):
        route_epoch = getattr(identity, 'route_epoch', None)
        generation = getattr(identity, 'generation', None)
        if (type(route_epoch) is not int or route_epoch <= 0 or
                type(generation) is not int or generation <= 0):
            raise ValueError('invalid PCM generation identity')
        if (type(start_sample_offset) is not int or
                not 0 <= start_sample_offset <= MAX_MONOTONIC_NS or
                type(max_lateness_ns) is not int or
                not 0 <= max_lateness_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid PCM schedule anchor')
        _checked_monotonic_ns(start_ns, 'PCM schedule anchor')
        if (type(capacity) is not int or not 1 <= capacity <= 256 or
                type(byte_capacity) is not int or
                not self.BYTES_PER_SAMPLE_FRAME <= byte_capacity <= 8 * 1024 * 1024):
            raise ValueError('invalid PCM schedule capacity')
        self.identity = identity
        self.pipeline_binding = pipeline_binding
        if pipeline_binding is not None:
            params = getattr(type(pipeline_binding), '__dataclass_params__', None)
            clock_domain_id = getattr(pipeline_binding, 'clock_domain_id', None)
            if (params is None or not params.frozen or
                    getattr(pipeline_binding, 'route_epoch', None) != route_epoch or
                    not isinstance(clock_domain_id, str) or
                    not re.fullmatch(r'[0-9a-f]{32}', clock_domain_id) or
                    not isinstance(getattr(pipeline_binding, 'route_session', None), str) or
                    not getattr(pipeline_binding, 'route_session', '') or
                    not isinstance(getattr(pipeline_binding, 'media_id', None), str) or
                    not getattr(pipeline_binding, 'media_id', '') or
                    type(getattr(pipeline_binding, 'media_generation', None)) is not int or
                    getattr(pipeline_binding, 'media_generation', -1) < 0 or
                    type(getattr(pipeline_binding, 'stream_index', None)) is not int or
                    getattr(pipeline_binding, 'stream_index', -1) < 0 or
                    type(getattr(pipeline_binding, 'state_revision', None)) is not int or
                    getattr(pipeline_binding, 'state_revision', 0) <= 0 or
                    type(getattr(pipeline_binding, 'roster_generation', None)) is not int or
                    getattr(pipeline_binding, 'roster_generation', -1) < 0 or
                    not isinstance(getattr(pipeline_binding, 'participants', None), frozenset) or
                    len(pipeline_binding.participants) < 1):
                raise ValueError('invalid mapped PCM pipeline binding')
        self.start_sample_offset = start_sample_offset
        self.start_ns = start_ns
        self.max_lateness_ns = max_lateness_ns
        self.capacity = capacity
        self.byte_capacity = byte_capacity
        self.pending = collections.deque()
        self.pending_bytes = 0
        self.last_source_end_sample = None
        self.last_arrival_ns = None
        self.last_now_ns = None
        self.revoked = False
        self.error = None

    def _revoke(self, reason):
        self.revoked = True
        self.error = reason
        self.pending.clear()
        self.pending_bytes = 0
        raise RuntimeError(reason)

    def submit(self, block, arrival_ns):
        """Queue one mapped decoder block and return its first sample deadline.

        Whole preroll blocks before the configured sample origin are discarded;
        a block crossing that origin is trimmed at a complete interleaved sample
        frame. The first non-preroll block must begin exactly at the origin.
        """
        if self.revoked:
            raise RuntimeError('mapped PCM queue revoked')
        try:
            identity = block.identity
            sample_offset = block.sample_offset
            sample_count = block.sample_count
            pcm = block.pcm_f32le
            decoder_pts = block.decoder_pts
            time_base_num = block.decoder_time_base_num
            time_base_den = block.decoder_time_base_den
        except AttributeError as exc:
            raise ValueError('invalid mapped PCM block') from exc
        if (identity != self.identity or
                type(sample_offset) is not int or
                not 0 <= sample_offset <= MAX_MONOTONIC_NS or
                type(sample_count) is not int or
                not 1 <= sample_count <= MAX_MONOTONIC_NS or
                not isinstance(pcm, bytes) or
                len(pcm) != sample_count * self.BYTES_PER_SAMPLE_FRAME or
                type(decoder_pts) is not int or decoder_pts == self.UNKNOWN_TS or
                type(time_base_num) is not int or not 1 <= time_base_num <= 1_000_000_000 or
                type(time_base_den) is not int or not 1 <= time_base_den <= 1_000_000_000 or
                type(arrival_ns) is not int or
                not 0 <= arrival_ns <= MAX_MONOTONIC_NS):
            self._revoke('invalid or stale mapped PCM block')
        if self.last_arrival_ns is not None and arrival_ns < self.last_arrival_ns:
            self._revoke('PCM arrival clock regressed')
        if self.last_now_ns is not None and arrival_ns < self.last_now_ns:
            self._revoke('PCM arrival precedes scheduler observation')
        end_sample = sample_offset + sample_count
        if end_sample > MAX_MONOTONIC_NS:
            self._revoke('decoded PCM sample offset exceeds signed 64-bit range')
        first_source_block = self.last_source_end_sample is None
        if (not first_source_block and sample_offset != self.last_source_end_sample):
            self._revoke('decoded PCM sample gap or overlap')
        self.last_source_end_sample = end_sample
        self.last_arrival_ns = arrival_ns

        if end_sample <= self.start_sample_offset:
            return None
        if first_source_block and sample_offset > self.start_sample_offset:
            self._revoke('decoded PCM starts after scheduled sample origin')
        trim_samples = max(0, self.start_sample_offset - sample_offset)
        sample_offset += trim_samples
        sample_count -= trim_samples
        pcm = pcm[trim_samples * self.BYTES_PER_SAMPLE_FRAME:]
        elapsed_ns = ((sample_offset - self.start_sample_offset) *
                      1_000_000_000 // self.SAMPLE_RATE)
        try:
            deadline_ns = _deadline_after(self.start_ns, elapsed_ns)
        except ValueError:
            self._revoke('mapped PCM deadline exceeds signed 64-bit range')
        if (arrival_ns > deadline_ns and
                arrival_ns - deadline_ns > self.max_lateness_ns):
            self._revoke('mapped PCM arrived too late')
        if len(self.pending) >= self.capacity or len(pcm) > self.byte_capacity - self.pending_bytes:
            self._revoke('mapped PCM queue overflow')
        self.pending.append(ScheduledPcmBlock(
            self.identity, sample_offset, sample_count, pcm, deadline_ns))
        self.pending_bytes += len(pcm)
        return deadline_ns

    def pop_due(self, now_ns):
        """Return one block whose playback deadline has arrived."""
        return self.pop_ready(now_ns)

    def pop_ready(self, now_ns, *, submit_ahead_ns=0):
        """Return one block inside the explicit consumer handoff horizon.

        A downstream callback normally needs PCM queued before its DAC deadline.
        ``submit_ahead_ns`` lets the single queue owner hand a future block to a
        bounded consumer early while retaining its immutable sample offset and
        deadline. It does not authorize playback; the consumer still applies the
        exact ticket/route gate at the final output handoff.
        """
        _checked_monotonic_ns(now_ns, 'scheduler time')
        if (type(submit_ahead_ns) is not int or
                not 0 <= submit_ahead_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid PCM consumer handoff horizon')
        if self.last_now_ns is not None and now_ns < self.last_now_ns:
            self._revoke('PCM scheduler clock regressed')
        self.last_now_ns = now_ns
        if self.revoked or not self.pending:
            return None
        deadline_ns = self.pending[0].deadline_ns
        if deadline_ns > now_ns and deadline_ns - now_ns > submit_ahead_ns:
            return None
        if (now_ns > deadline_ns and
                now_ns - deadline_ns > self.max_lateness_ns):
            self._revoke('queued PCM missed submit deadline')
        block = self.pending.popleft()
        self.pending_bytes -= len(block.pcm_f32le)
        return block

    def priming_evidence(self, observed_ns):
        """Snapshot the still-queued prefix before its exact scheduled start.

        Evidence is unavailable for unbound queues, empty/revoked queues,
        post-deadline observations, or any prefix that no longer begins at the
        configured sample origin. The caller supplies one server monotonic time.
        """
        _checked_monotonic_ns(observed_ns, 'PCM priming observation time')
        if self.last_now_ns is not None and observed_ns < self.last_now_ns:
            self._revoke('PCM priming clock regressed')
        self.last_now_ns = observed_ns
        if (self.revoked or self.pipeline_binding is None or not self.pending or
                observed_ns < self.last_arrival_ns or observed_ns >= self.start_ns):
            return None

        expected_offset = self.start_sample_offset
        queued_bytes = 0
        for block in self.pending:
            if (not isinstance(block, ScheduledPcmBlock) or
                    block.identity != self.identity or
                    type(block.sample_offset) is not int or
                    block.sample_offset != expected_offset or
                    type(block.sample_count) is not int or block.sample_count <= 0 or
                    not isinstance(block.pcm_f32le, bytes) or
                    len(block.pcm_f32le) !=
                    block.sample_count * self.BYTES_PER_SAMPLE_FRAME):
                self._revoke('mapped PCM priming prefix is not contiguous')
            elapsed_ns = ((block.sample_offset - self.start_sample_offset) *
                          1_000_000_000 // self.SAMPLE_RATE)
            try:
                expected_deadline = _deadline_after(self.start_ns, elapsed_ns)
            except ValueError:
                self._revoke('mapped PCM deadline exceeds signed 64-bit range')
            if block.deadline_ns != expected_deadline:
                self._revoke('mapped PCM priming deadline mismatch')
            expected_offset += block.sample_count
            queued_bytes += len(block.pcm_f32le)
        queued_samples = expected_offset - self.start_sample_offset
        if queued_bytes != self.pending_bytes:
            self._revoke('mapped PCM priming byte count mismatch')
        if queued_samples <= 0:
            return None
        return MappedPcmPrimingEvidence(
            pipeline_binding=self.pipeline_binding,
            decoder_identity=self.identity,
            start_sample_offset=self.start_sample_offset,
            start_ns=self.start_ns,
            observed_ns=observed_ns,
            queued_samples=queued_samples,
            queued_bytes=queued_bytes,
            queued_blocks=len(self.pending),
        )

    def clear(self):
        """Drop queued PCM and permanently revoke this decoder generation."""
        self.pending.clear()
        self.pending_bytes = 0
        self.revoked = True
        self.error = 'mapped PCM queue cleared'


class ArrivalTiming:
    def __init__(self, time_base_num, time_base_den):
        if any(type(v) is not int or not 1 <= v <= 1_000_000_000
               for v in (time_base_num, time_base_den)):
            raise ValueError('invalid time base')
        self.num, self.den = time_base_num, time_base_den
        self.count = 0
        self.first_pts = self.last_pts = None
        self.first_ns = self.last_ns = None
        self.min_error_ns = self.max_error_ns = None

    def observe(self, pts, arrival_ns):
        """Record a packet; return cumulative arrival-minus-media delta in ns.

        Integer division rounds toward negative infinity to preserve integer-only
        arithmetic. Duplicate PTS is permitted; decreasing timestamps are not.
        Invalid input leaves the aggregate unchanged.
        """
        if type(pts) is not int or pts == -(1 << 63) or type(arrival_ns) is not int:
            raise ValueError('invalid timestamp')
        if self.count and (pts < self.last_pts or arrival_ns < self.last_ns):
            raise ValueError('timestamps must not decrease')
        if not self.count:
            self.first_pts, self.first_ns = pts, arrival_ns
        error = (arrival_ns - self.first_ns -
                 (pts - self.first_pts) * self.num * 1_000_000_000 // self.den)
        self.last_pts, self.last_ns = pts, arrival_ns
        self.count += 1
        self.min_error_ns = error if self.min_error_ns is None else min(self.min_error_ns, error)
        self.max_error_ns = error if self.max_error_ns is None else max(self.max_error_ns, error)
        return error

    def snapshot(self):
        return dict(packets=self.count, relative_arrival_error_ns=(None if not self.count else
                    self.last_ns - self.first_ns -
                    (self.last_pts - self.first_pts) * self.num * 1_000_000_000 // self.den),
                    min_relative_arrival_error_ns=self.min_error_ns,
                    max_relative_arrival_error_ns=self.max_error_ns)
