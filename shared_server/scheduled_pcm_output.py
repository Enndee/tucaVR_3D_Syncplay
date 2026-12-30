"""Bounded scheduled-PCM consumer core for a future device callback adapter.

This module owns no device, stream, decoder, or server route. A caller submits
the ticket owner's immutable 48 kHz, six-channel PCM blocks, then invokes
``render`` from its output callback with the estimated server-monotonic time of
the first DAC frame. The caller must provide an exact-ticket guard on every
submission and callback and must treat ``fault`` as a route failure.

The callback path never waits for the queue lock: contention, output underflow,
clock regression, or a late sample fails closed with silence. This core does
not establish a PortAudio-to-server clock mapping or prove physical output.
"""

from collections import deque
from dataclasses import dataclass
import threading

try:
    from .audio_timing import MAX_MONOTONIC_NS, ScheduledPcmBlock
except ImportError:
    from audio_timing import MAX_MONOTONIC_NS, ScheduledPcmBlock


SAMPLE_RATE = 48_000
CHANNELS = 6
BYTES_PER_FRAME = CHANNELS * 4
_NANOSECONDS_PER_SECOND = 1_000_000_000
_SAMPLE_QUANTIZATION_NS = (
    _NANOSECONDS_PER_SECOND + SAMPLE_RATE - 1) // SAMPLE_RATE


@dataclass(frozen=True)
class ScheduledPcmOutputStatus:
    """Owner-thread diagnostic snapshot; callback-filled PCM is not acoustic proof."""

    identity: object | None
    submitted_sample_frames: int
    callback_filled_sample_frames: int
    pending_blocks: int
    pending_bytes: int
    drain_requested: bool
    cancelled: bool
    failed: bool
    failure_reason: str | None


def _sample_deadline_ns(start_ns, start_sample, sample_offset):
    if sample_offset < start_sample:
        raise ValueError('PCM sample precedes the output anchor')
    elapsed_ns = ((sample_offset - start_sample) * _NANOSECONDS_PER_SECOND //
                  SAMPLE_RATE)
    deadline_ns = start_ns + elapsed_ns
    if deadline_ns > MAX_MONOTONIC_NS:
        raise ValueError('PCM sample deadline exceeds signed 64-bit range')
    return deadline_ns


def _first_frame_at_or_after(deadline_ns, buffer_start_ns):
    if deadline_ns <= buffer_start_ns:
        return 0
    delta_ns = deadline_ns - buffer_start_ns
    return (delta_ns * SAMPLE_RATE + _NANOSECONDS_PER_SECOND - 1) // _NANOSECONDS_PER_SECOND


class ScheduledPcmOutputBuffer:
    """Single-producer, callback-consumer queue with sample-deadline placement.

    The producer calls ``submit(block, can_submit)`` from the ticketed queue
    owner. One output callback thread calls ``render`` with a caller-provided
    DAC-to-server monotonic timestamp and the exact route/ticket guard. The
    queue is bounded by both block count and bytes. Blocks must be contiguous
    and keep the scheduler's original per-sample deadlines.

    ``render`` returns ``silent``, ``rendered``, ``drained``, ``gated``,
    ``cancelled`` or ``fault``. A device adapter should translate ``drained``
    to its graceful callback-stop signal, poll ``failure_reason`` from an owner
    thread, and abort on ``fault`` or ``cancelled``.
    """

    def __init__(self, *, max_lateness_ns, max_blocks=32,
                 max_bytes=8 * 1024 * 1024,
                 max_clock_jitter_ns=2_000_000):
        if (type(max_lateness_ns) is not int or
                not 0 <= max_lateness_ns <= MAX_MONOTONIC_NS):
            raise ValueError('invalid scheduled PCM output lateness bound')
        if type(max_blocks) is not int or not 1 <= max_blocks <= 256:
            raise ValueError('invalid scheduled PCM output block capacity')
        if (type(max_bytes) is not int or
                not BYTES_PER_FRAME <= max_bytes <= 64 * 1024 * 1024):
            raise ValueError('invalid scheduled PCM output byte capacity')
        if (type(max_clock_jitter_ns) is not int or
                not 0 <= max_clock_jitter_ns <= 10_000_000):
            raise ValueError('invalid scheduled PCM clock jitter tolerance')
        self.max_lateness_ns = max_lateness_ns
        self.max_blocks = max_blocks
        self.max_bytes = max_bytes
        self.max_clock_jitter_ns = max_clock_jitter_ns
        self.dac_jitter_clamped_count = 0
        self._lock = threading.Lock()
        self._pending = deque()
        self._pending_bytes = 0
        self._submitted_sample_frames = 0
        self._callback_filled_sample_frames = 0
        self._identity = None
        self._start_sample_offset = None
        self._start_ns = None
        self._accepted_end_sample = None
        self._head_consumed_samples = 0
        self._last_dac_start_ns = None
        self._drain_requested = False
        self._cancelled = False
        self._callback_failed = False
        self.failure_reason = None

    @property
    def pending_blocks(self):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return len(self._pending)
        finally:
            self._lock.release()

    @property
    def identity(self):
        """Return the accepted generation identity from an owner thread."""
        with self._lock:
            return self._identity

    @property
    def pending_bytes(self):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._pending_bytes
        finally:
            self._lock.release()

    def status_snapshot(self):
        """Read queue handoff counters outside the real-time callback."""
        with self._lock:
            return ScheduledPcmOutputStatus(
                identity=self._identity,
                submitted_sample_frames=self._submitted_sample_frames,
                callback_filled_sample_frames=self._callback_filled_sample_frames,
                pending_blocks=len(self._pending),
                pending_bytes=self._pending_bytes,
                drain_requested=self._drain_requested,
                cancelled=self._cancelled,
                failed=self._callback_failed,
                failure_reason=self.failure_reason)

    @property
    def failed(self):
        return self._callback_failed

    @property
    def cancelled(self):
        return self._cancelled

    def _latch_failure(self, reason):
        if not self._callback_failed:
            self.failure_reason = reason
            self._callback_failed = True

    @staticmethod
    def _validate_block(block):
        if not isinstance(block, ScheduledPcmBlock):
            raise ValueError('scheduled PCM block required')
        route_epoch = getattr(block.identity, 'route_epoch', None)
        generation = getattr(block.identity, 'generation', None)
        if (type(route_epoch) is not int or route_epoch <= 0 or
                type(generation) is not int or generation <= 0 or
                type(block.sample_offset) is not int or
                not 0 <= block.sample_offset <= MAX_MONOTONIC_NS or
                type(block.sample_count) is not int or
                not 0 < block.sample_count <= MAX_MONOTONIC_NS or
                type(block.deadline_ns) is not int or
                not 0 <= block.deadline_ns <= MAX_MONOTONIC_NS or
                not isinstance(block.pcm_f32le, bytes) or
                len(block.pcm_f32le) != block.sample_count * BYTES_PER_FRAME):
            raise ValueError('invalid scheduled PCM output block')

    def submit(self, block, can_submit):
        """Accept one contiguous block without waiting on device playback."""
        if not callable(can_submit):
            raise ValueError('ticket submission guard required')
        if self._callback_failed or self._cancelled or self._drain_requested:
            import logging
            logging.getLogger(__name__).warning(
                'Scheduled PCM submit rejected state: callback_failed=%s cancelled=%s drain=%s failure=%r',
                self._callback_failed, self._cancelled, self._drain_requested, self.failure_reason)
            return False
        self._validate_block(block)
        if not can_submit():
            return False
        with self._lock:
            if self._callback_failed or self._cancelled or self._drain_requested:
                return False
            if not can_submit():
                return False
            if self._identity is None:
                start_sample_offset = block.sample_offset
                start_ns = block.deadline_ns
                accepted_end_sample = start_sample_offset + block.sample_count
                if accepted_end_sample > MAX_MONOTONIC_NS:
                    return False
                self._identity = block.identity
                self._start_sample_offset = start_sample_offset
                self._start_ns = start_ns
                self._accepted_end_sample = accepted_end_sample
            else:
                if (block.identity != self._identity or
                        block.sample_offset != self._accepted_end_sample):
                    return False
                try:
                    expected_deadline_ns = _sample_deadline_ns(
                        self._start_ns, self._start_sample_offset,
                        block.sample_offset)
                except ValueError:
                    return False
                if block.deadline_ns != expected_deadline_ns:
                    return False
                accepted_end_sample = block.sample_offset + block.sample_count
                if accepted_end_sample > MAX_MONOTONIC_NS:
                    return False
            block_bytes = len(block.pcm_f32le)
            if (len(self._pending) >= self.max_blocks or
                    block_bytes > self.max_bytes - self._pending_bytes):
                import logging
                logging.getLogger(__name__).warning(
                    'Scheduled PCM buffer full: pending=%d/%d bytes=%d/%d block_bytes=%d',
                    len(self._pending), self.max_blocks,
                    self._pending_bytes, self.max_bytes, block_bytes)
                return False
            # Keep the guard adjacent to the bounded handoff. The callback also
            # checks it immediately before exposing samples to the output buffer.
            if not can_submit():
                return False
            self._pending.append((block, memoryview(block.pcm_f32le)))
            self._pending_bytes += block_bytes
            self._submitted_sample_frames += block.sample_count
            self._accepted_end_sample = accepted_end_sample
            return True

    def begin_drain(self):
        """Mark the accepted sample prefix final; callbacks may then stop cleanly."""
        with self._lock:
            if self._cancelled or self._callback_failed:
                return False
            self._drain_requested = True
            return True

    def cancel(self):
        """Discard queued PCM after route revocation; safe outside the callback."""
        with self._lock:
            self._cancelled = True
            self._pending.clear()
            self._pending_bytes = 0
            self._head_consumed_samples = 0
        return True

    @staticmethod
    def _silence(outdata, silence_buffer=None):
        fill = getattr(outdata, 'fill', None)
        if callable(fill):
            fill(0)
            return
        if (isinstance(silence_buffer, bytes) and
                len(silence_buffer) == len(outdata)):
            outdata[:] = silence_buffer
            return
        outdata[:] = bytes(len(outdata))

    def render(self, outdata, frames, dac_start_ns, can_render, *,
               device_underflow=False, silence_buffer=None):
        """Fill one callback buffer; ``dac_start_ns`` is its first DAC frame.

        The supplied time must already be translated into the same server-local
        monotonic domain used by the scheduled blocks. No clock conversion is
        guessed here. This method never blocks waiting for the producer.
        """
        try:
            self._silence(outdata, silence_buffer)
            if self._callback_failed:
                return 'fault'
            if self._cancelled:
                return 'cancelled'
            if (type(frames) is not int or not 1 <= frames <= 8192 or
                    type(dac_start_ns) is not int or
                    not 0 <= dac_start_ns <= MAX_MONOTONIC_NS or
                    not callable(can_render)):
                self._latch_failure('invalid_callback_timing')
                return 'fault'
            if device_underflow:
                self._latch_failure('device_output_underflow')
                return 'fault'
            if not can_render():
                return 'gated'
            dac_end_ns = dac_start_ns + (
                frames * _NANOSECONDS_PER_SECOND // SAMPLE_RATE)
            if dac_end_ns > MAX_MONOTONIC_NS:
                self._latch_failure('callback_deadline_overflow')
                return 'fault'
            if (self._last_dac_start_ns is not None and
                    dac_start_ns < self._last_dac_start_ns):
                regression_ns = self._last_dac_start_ns - dac_start_ns
                if regression_ns <= self.max_clock_jitter_ns:
                    # Windows WASAPI outputBufferDacTime can jitter backward by
                    # ~0.2 ms between consecutive burst callbacks while the
                    # stream keeps advancing monotonically. Clamp small noise
                    # and still fail closed on any genuine clock regression.
                    self.dac_jitter_clamped_count += 1
                    dac_start_ns = self._last_dac_start_ns
                else:
                    import logging
                    logging.getLogger(__name__).warning(
                        'Scheduled PCM device_clock_regressed: dac_start_ns=%d last_dac_start_ns=%d delta_ns=%d frames=%d',
                        dac_start_ns, self._last_dac_start_ns,
                        dac_start_ns - self._last_dac_start_ns, frames)
                    self._latch_failure('device_clock_regressed')
                    return 'fault'
            self._last_dac_start_ns = dac_start_ns
            try:
                output_bytes = memoryview(outdata).cast('B')
            except (TypeError, ValueError):
                self._latch_failure('callback_output_buffer_invalid')
                return 'fault'
            if len(output_bytes) != frames * BYTES_PER_FRAME:
                self._latch_failure('callback_output_size_mismatch')
                return 'fault'
            if not self._lock.acquire(blocking=False):
                self._latch_failure('callback_queue_contention')
                return 'fault'
            rendered = False
            callback_filled_samples = 0
            try:
                if self._cancelled:
                    return 'cancelled'
                frame_cursor = 0
                while frame_cursor < frames:
                    if not self._pending:
                        if self._drain_requested:
                            break
                        if self._start_ns is None:
                            break
                        expected_deadline = _sample_deadline_ns(
                            self._start_ns, self._start_sample_offset,
                            self._accepted_end_sample)
                        due_frame = _first_frame_at_or_after(
                            expected_deadline, dac_start_ns)
                        if due_frame >= frames:
                            break
                        self._latch_failure('scheduled_pcm_underflow')
                        self._silence(outdata, silence_buffer)
                        return 'fault'

                    block, pcm_view = self._pending[0]
                    current_sample = block.sample_offset + self._head_consumed_samples
                    current_deadline = _sample_deadline_ns(
                        self._start_ns, self._start_sample_offset, current_sample)
                    due_frame = _first_frame_at_or_after(current_deadline, dac_start_ns)
                    if due_frame >= frames:
                        break
                    frame_time_ns = dac_start_ns + (
                        due_frame * _NANOSECONDS_PER_SECOND // SAMPLE_RATE)
                    lateness_limit_ns = min(
                        MAX_MONOTONIC_NS,
                        self.max_lateness_ns + _SAMPLE_QUANTIZATION_NS)
                    if (frame_time_ns > current_deadline and
                            frame_time_ns - current_deadline > lateness_limit_ns):
                        self._latch_failure('scheduled_pcm_sample_late')
                        self._silence(outdata, silence_buffer)
                        return 'fault'
                    frame_cursor = max(frame_cursor, due_frame)
                    if frame_cursor >= frames:
                        break
                    source_sample = self._head_consumed_samples
                    count = min(block.sample_count - source_sample,
                                frames - frame_cursor)
                    source_begin = source_sample * BYTES_PER_FRAME
                    dest_begin = frame_cursor * BYTES_PER_FRAME
                    byte_count = count * BYTES_PER_FRAME
                    output_bytes[dest_begin:dest_begin + byte_count] = (
                        pcm_view[source_begin:source_begin + byte_count])
                    rendered = True
                    callback_filled_samples += count
                    frame_cursor += count
                    self._head_consumed_samples += count
                    self._pending_bytes -= byte_count
                    if self._head_consumed_samples == block.sample_count:
                        self._pending.popleft()
                        self._head_consumed_samples = 0

                if not can_render():
                    self._silence(outdata, silence_buffer)
                    return 'gated'
                if self._cancelled:
                    self._silence(outdata, silence_buffer)
                    return 'cancelled'
                self._callback_filled_sample_frames += callback_filled_samples
                if self._drain_requested and not self._pending:
                    return 'drained'
                return 'rendered' if rendered else 'silent'
            finally:
                self._lock.release()
        except Exception:
            self._latch_failure('scheduled_pcm_callback_failed')
            try:
                self._silence(outdata, silence_buffer)
            except Exception:
                pass
            return 'fault'


__all__ = ['ScheduledPcmOutputBuffer', 'ScheduledPcmOutputStatus']
