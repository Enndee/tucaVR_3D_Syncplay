"""Generation-owned timestamp-aware decode seam (no decoder backend bundled).

This module deliberately does not import PyAV or connect to the live Quest sink.
The injected decoder must return timestamped decoded frames; FIFO association of
packet PTS with untagged PCM is explicitly not accepted by this contract.
"""

from collections import deque
from dataclasses import dataclass
from enum import Enum, auto
from fractions import Fraction
import math
import queue
import struct
import threading
import time
from typing import Iterable, Protocol

from quest_audio_receiver import MAX_RECORD, UNKNOWN_TS, validate_ac3
from ticketed_audio_diagnostics import DecodedPcmQueueFull

SAMPLE_RATE = 48_000
CHANNELS = 6
SAMPLES_PER_AC3_FRAME = 1_536
MAX_TIME_BASE_COMPONENT = 1_000_000_000
MAX_DECODED_SAMPLES_PER_FRAME = 65_536
MAX_SAMPLE_OFFSET = (1 << 63) - 1
DEFAULT_MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class DecoderGeneration:
    """Local immutable route/generation identity; not a wire credential."""

    route_epoch: int
    generation: int


@dataclass(frozen=True)
class TimedAc3Packet:
    """One validated encoded record with its original rational timestamps."""

    data: bytes
    identity: DecoderGeneration
    pts: int
    dts: int
    time_base_num: int
    time_base_den: int


@dataclass(frozen=True)
class DecodedAudioFrame:
    """Timestamp-bearing decoder output, expressed as interleaved float32 PCM."""

    identity: DecoderGeneration
    pts: int
    time_base_num: int
    time_base_den: int
    sample_rate: int
    channels: int
    sample_count: int
    pcm_f32le: bytes


@dataclass(frozen=True)
class MappedPcmBlock:
    """Validated PCM range on this generation's exact media sample timeline."""

    identity: DecoderGeneration
    sample_offset: int
    sample_count: int
    pcm_f32le: bytes
    decoder_pts: int
    decoder_time_base_num: int
    decoder_time_base_den: int


class TimestampedDecoder(Protocol):
    """Single-owner decoder API required by a backend adapter."""

    def decode(self, packet: TimedAc3Packet) -> Iterable[DecodedAudioFrame]: ...

    def flush(self) -> Iterable[DecodedAudioFrame]: ...

    def close(self) -> None: ...


class DecodeSessionState(Enum):
    CREATED = auto()
    RUNNING = auto()
    INPUT_CLOSED = auto()
    CANCELLING = auto()
    COMPLETED = auto()
    CANCELLED = auto()
    FAILED = auto()
    QUARANTINED = auto()


def _valid_int64(value, *, allow_unknown=False):
    return (type(value) is int and -(1 << 63) <= value < (1 << 63) and
            (allow_unknown or value != UNKNOWN_TS))


def _valid_time_base(num, den):
    return (type(num) is int and type(den) is int and
            1 <= num <= MAX_TIME_BASE_COMPONENT and
            1 <= den <= MAX_TIME_BASE_COMPONENT)


class TimestampedDecodeSession:
    """One bounded decoder worker for exactly one route/generation.

    Admission validates and enqueues only; decoding, flush, and close all belong
    to one worker thread. A fresh instance is required after reset/seek. Queue or
    output overflow, invalid decoder output, and decoder errors fail the whole
    generation closed. Cancellation cannot interrupt a decoder call already in
    progress; a join timeout permanently quarantines this session.

    This is an injectable software seam only. It does not select a decoder,
    authorize a sink, fill media gaps, schedule playback, or claim presentation.
    """

    def __init__(self, identity, *, origin_pts, time_base_num, time_base_den,
                 decoder_factory, sample_rate=SAMPLE_RATE, channels=CHANNELS,
                 max_queue_records=16, max_queue_bytes=1_048_576,
                 max_output_blocks=16,
                 max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES):
        self._validate_configuration(
            identity, origin_pts, time_base_num, time_base_den, decoder_factory,
            sample_rate, channels, max_queue_records, max_queue_bytes,
            max_output_blocks, max_output_bytes)
        self.identity = identity
        self.origin_pts = origin_pts
        self.time_base_num = time_base_num
        self.time_base_den = time_base_den
        self.sample_rate = sample_rate
        self.channels = channels
        self.max_queue_records = max_queue_records
        self.max_queue_bytes = max_queue_bytes
        self.max_output_blocks = max_output_blocks
        self.max_output_bytes = max_output_bytes
        self._decoder_factory = decoder_factory

        self._condition = threading.Condition()
        self._packets = deque()
        self._queued_bytes = 0
        self._output = deque()
        self._output_bytes = 0
        self._last_packet_pts = None
        self._last_packet_end_sample = None
        self._last_output_end_sample = None
        self._state = DecodeSessionState.CREATED
        self._failure = None
        self._cancel_requested = False
        self._worker = None
        self._worker_ident = None
        self._worker_ready = threading.Event()
        self._worker_done = threading.Event()

    @staticmethod
    def _validate_configuration(identity, origin_pts, time_base_num, time_base_den,
                                decoder_factory, sample_rate, channels,
                                max_queue_records, max_queue_bytes,
                                max_output_blocks, max_output_bytes):
        if (not isinstance(identity, DecoderGeneration) or
                type(identity.route_epoch) is not int or identity.route_epoch <= 0 or
                type(identity.generation) is not int or identity.generation <= 0):
            raise ValueError('invalid decoder generation identity')
        if not _valid_int64(origin_pts) or not _valid_time_base(
                time_base_num, time_base_den):
            raise ValueError('invalid decoder media origin or time base')
        if not callable(decoder_factory):
            raise ValueError('decoder factory is required')
        if type(sample_rate) is not int or sample_rate != SAMPLE_RATE:
            raise ValueError('decoder output must be 48 kHz')
        if type(channels) is not int or channels != CHANNELS:
            raise ValueError('decoder output must be six-channel PCM')
        if type(max_queue_records) is not int or not 1 <= max_queue_records <= 256:
            raise ValueError('invalid encoded queue record capacity')
        if (type(max_queue_bytes) is not int or
                not MAX_RECORD <= max_queue_bytes <= 64 * MAX_RECORD):
            raise ValueError('invalid encoded queue byte capacity')
        if type(max_output_blocks) is not int or not 1 <= max_output_blocks <= 256:
            raise ValueError('invalid decoded queue capacity')
        if (type(max_output_bytes) is not int or
                not CHANNELS * 4 <= max_output_bytes <= MAX_OUTPUT_BYTES):
            raise ValueError('invalid decoded queue byte capacity')

    @property
    def state(self):
        with self._condition:
            return self._state

    @property
    def failure(self):
        with self._condition:
            return self._failure

    @property
    def queued_bytes(self):
        with self._condition:
            return self._queued_bytes

    @property
    def output_bytes(self):
        with self._condition:
            return self._output_bytes

    @property
    def worker_ident(self):
        with self._condition:
            return self._worker_ident

    def wait_ready(self, timeout=None):
        """Wait until decoder construction has completed on its owner thread.

        A caller that must not accept a burst of encoded packets before the
        decoder is available can use this as a startup barrier. A failed or
        cancelled worker also releases the wait, but is not reported ready.
        """
        if timeout is not None and (
                type(timeout) not in (int, float) or
                not math.isfinite(timeout) or timeout < 0):
            raise ValueError('invalid decoder readiness timeout')
        if not self._worker_ready.wait(timeout):
            return False
        with self._condition:
            return (self._worker_ident is not None and
                    self._state is DecodeSessionState.RUNNING)

    def start(self):
        with self._condition:
            if self._state is not DecodeSessionState.CREATED:
                raise RuntimeError('decode session can only be started once')
            self._state = DecodeSessionState.RUNNING
            self._worker = threading.Thread(
                target=self._run, name=f'q3-decode-{self.identity.generation}',
                daemon=True)
            try:
                self._worker.start()
            except Exception as exc:
                self._failure = exc
                self._state = DecodeSessionState.FAILED
                self._worker_done.set()
                self._condition.notify_all()
                raise
        return self

    def admit(self, packet):
        """Validate one record and enqueue without waiting for decoder progress."""
        try:
            frame_count, sample_offset = self._validate_packet(packet)
        except (TypeError, ValueError) as exc:
            with self._condition:
                if self._state is DecodeSessionState.RUNNING:
                    self._fail_locked(exc)
            raise
        packet_end = sample_offset + frame_count * SAMPLES_PER_AC3_FRAME
        with self._condition:
            if self._state is not DecodeSessionState.RUNNING:
                raise RuntimeError('decode session is not accepting input')
            if (self._last_packet_pts is not None and
                    packet.pts <= self._last_packet_pts):
                error = ValueError('packet PTS must strictly increase')
                self._fail_locked(error)
                raise error
            if (self._last_packet_end_sample is not None and
                    sample_offset < self._last_packet_end_sample):
                error = ValueError('encoded packet PTS overlaps prior AC-3 frames')
                self._fail_locked(error)
                raise error
            if (len(self._packets) >= self.max_queue_records or
                    len(packet.data) > self.max_queue_bytes - self._queued_bytes):
                error = BufferError('encoded decoder queue capacity exceeded')
                self._fail_locked(error)
                raise error
            self._packets.append(packet)
            self._queued_bytes += len(packet.data)
            self._last_packet_pts = packet.pts
            self._last_packet_end_sample = packet_end
            self._condition.notify_all()

    def finish_input(self):
        """Fence new input; worker flushes only after all admitted records decode."""
        with self._condition:
            if self._state is not DecodeSessionState.RUNNING:
                raise RuntimeError('decode session is not active')
            if self._last_packet_pts is None:
                error = ValueError('cannot cleanly finish an empty decoder generation')
                self._fail_locked(error)
                raise error
            self._state = DecodeSessionState.INPUT_CLOSED
            self._condition.notify_all()

    def cancel(self):
        """Revoke this exact generation and discard work not yet handed out."""
        with self._condition:
            if self._state is DecodeSessionState.CREATED:
                self._state = DecodeSessionState.CANCELLED
                self._worker_done.set()
            elif self._state is DecodeSessionState.COMPLETED:
                self._clear_output_locked()
            elif self._state in (DecodeSessionState.CANCELLED,
                                 DecodeSessionState.FAILED,
                                 DecodeSessionState.QUARANTINED):
                return
            else:
                self._cancel_requested = True
                self._state = DecodeSessionState.CANCELLING
                self._clear_queues_locked()
            self._condition.notify_all()

    def take_output(self, timeout=None):
        """Return a mapping block, or ``None`` on timeout/termination.

        Each returned block has passed timestamp, identity, format and PCM
        validation, but the session may still fail later. This method is a
        bounded worker-to-consumer handoff, not playback authorization. A future
        consumer must independently enforce route/generation cancellation,
        scheduler/start authorization and failure handling. A block already
        handed downstream cannot be recalled by a later decoder failure.
        """
        if timeout is not None and (
                type(timeout) not in (int, float) or
                not math.isfinite(timeout) or timeout < 0):
            raise ValueError('invalid output wait timeout')
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while not self._output:
                if self._is_terminal_locked():
                    return None
                if deadline is None:
                    self._condition.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self._condition.wait(remaining)
            block = self._output.popleft()
            self._output_bytes -= len(block.pcm_f32le)
            return block

    def join(self, timeout=None):
        """Join the owner; timeout cancels and quarantines the generation."""
        if timeout is not None and (
                type(timeout) not in (int, float) or
                not math.isfinite(timeout) or timeout < 0):
            raise ValueError('invalid decoder join timeout')
        with self._condition:
            worker = self._worker
            if worker is None:
                return self._worker_done.is_set()
        worker.join(timeout)
        if worker.is_alive():
            with self._condition:
                self._cancel_requested = True
                self._state = DecodeSessionState.QUARANTINED
                self._clear_queues_locked()
                self._condition.notify_all()
            return False
        return True

    def wait_worker_done(self, timeout=None):
        """Wait for worker cleanup without cancelling or quarantining on timeout.

        Unlike ``join()``, this observation is suitable for an external
        cancellation-aware owner that must keep checking another event while
        decoder flush/close remains in progress.
        """
        if timeout is not None and (
                type(timeout) not in (int, float) or
                not math.isfinite(timeout) or timeout < 0):
            raise ValueError('invalid decoder completion wait timeout')
        return self._worker_done.wait(timeout)

    def _validate_packet(self, packet):
        if not isinstance(packet, TimedAc3Packet):
            raise ValueError('invalid timed AC-3 packet')
        if packet.identity != self.identity:
            raise ValueError('packet belongs to a different decoder generation')
        if (not _valid_int64(packet.pts) or
                not _valid_int64(packet.dts, allow_unknown=True) or
                type(packet.time_base_num) is not int or
                packet.time_base_num != self.time_base_num or
                type(packet.time_base_den) is not int or
                packet.time_base_den != self.time_base_den or
                not _valid_time_base(packet.time_base_num, packet.time_base_den)):
            raise ValueError('invalid packet timestamp or time base')
        if not isinstance(packet.data, bytes) or not 0 < len(packet.data) <= MAX_RECORD:
            raise ValueError('encoded packet size is outside protocol bounds')
        frame_count = validate_ac3(packet.data)
        scaled = ((packet.pts - self.origin_pts) * self.time_base_num *
                  self.sample_rate)
        if scaled < 0 or scaled % self.time_base_den:
            raise ValueError('packet PTS does not map to an exact generation sample')
        sample_offset = scaled // self.time_base_den
        if (sample_offset > MAX_SAMPLE_OFFSET or
                sample_offset % SAMPLES_PER_AC3_FRAME):
            raise ValueError('packet PTS is not AC-3 frame aligned')
        if sample_offset + frame_count * SAMPLES_PER_AC3_FRAME > MAX_SAMPLE_OFFSET:
            raise ValueError('packet sample range exceeds the generation bound')
        return frame_count, sample_offset

    def _run(self):
        decoder = None
        clean_eof = False
        try:
            decoder = self._decoder_factory()
            with self._condition:
                self._worker_ident = threading.get_ident()
                self._condition.notify_all()
            self._worker_ready.set()
            while True:
                with self._condition:
                    while (not self._packets and
                           self._state not in (DecodeSessionState.INPUT_CLOSED,
                                               DecodeSessionState.CANCELLING,
                                               DecodeSessionState.FAILED,
                                               DecodeSessionState.QUARANTINED)):
                        self._condition.wait()
                    if (self._cancel_requested or
                            self._state in (DecodeSessionState.FAILED,
                                            DecodeSessionState.QUARANTINED)):
                        break
                    if self._packets:
                        packet = self._packets.popleft()
                        self._queued_bytes -= len(packet.data)
                    elif self._state is DecodeSessionState.INPUT_CLOSED:
                        break
                    else:
                        continue

                for frame in decoder.decode(packet):
                    if not self._publish(frame):
                        break
                with self._condition:
                    if self._cancel_requested or self._state in (
                            DecodeSessionState.FAILED,
                            DecodeSessionState.QUARANTINED):
                        break

            with self._condition:
                should_flush = (self._state is DecodeSessionState.INPUT_CLOSED and
                                not self._cancel_requested and
                                self._failure is None)
            if should_flush:
                for frame in decoder.flush():
                    if not self._publish(frame):
                        break
                with self._condition:
                    clean_eof = (not self._cancel_requested and
                                 self._failure is None and
                                 self._state is DecodeSessionState.INPUT_CLOSED)
        except Exception as exc:
            with self._condition:
                # Cancellation is the terminal decision for a revoked generation.
                # A backend may surface an error while an in-flight call unwinds;
                # it must not turn that already-cancelled session into FAILED.
                # Close errors are handled separately below and still quarantine.
                if (self._state is not DecodeSessionState.QUARANTINED and
                        not self._cancel_requested):
                    self._fail_locked(exc)
        finally:
            close_error = None
            if decoder is not None:
                try:
                    decoder.close()
                except Exception as exc:
                    close_error = exc
            with self._condition:
                if close_error is not None:
                    self._failure = close_error
                    self._state = DecodeSessionState.QUARANTINED
                    self._cancel_requested = True
                    self._clear_queues_locked()
                elif self._state is DecodeSessionState.QUARANTINED:
                    self._clear_queues_locked()
                elif self._failure is not None:
                    self._state = DecodeSessionState.FAILED
                    self._clear_queues_locked()
                elif self._cancel_requested:
                    self._state = DecodeSessionState.CANCELLED
                    self._clear_queues_locked()
                elif clean_eof:
                    self._state = DecodeSessionState.COMPLETED
                else:
                    self._failure = RuntimeError('decoder worker ended without clean EOF')
                    self._state = DecodeSessionState.FAILED
                    self._clear_queues_locked()
                self._worker_done.set()
                self._condition.notify_all()
            self._worker_ready.set()

    def _publish(self, frame):
        # Avoid validating or materializing PCM after cancellation/fencing. The
        # state is rechecked below because cancellation may race with mapping.
        with self._condition:
            if (self._cancel_requested or self._state in (
                    DecodeSessionState.FAILED,
                    DecodeSessionState.QUARANTINED,
                    DecodeSessionState.CANCELLING,
                    DecodeSessionState.CANCELLED)):
                return False
        block = self._map_frame(frame)
        with self._condition:
            if (self._cancel_requested or self._state in (
                    DecodeSessionState.FAILED,
                    DecodeSessionState.QUARANTINED,
                    DecodeSessionState.CANCELLING,
                    DecodeSessionState.CANCELLED)):
                return False
            block_bytes = len(block.pcm_f32le)
            if (len(self._output) >= self.max_output_blocks or
                    block_bytes > self.max_output_bytes - self._output_bytes):
                self._fail_locked(DecodedPcmQueueFull(
                    'decoded PCM queue capacity exceeded'))
                return False
            self._output.append(block)
            self._output_bytes += block_bytes
            self._condition.notify_all()
            return True

    def _map_frame(self, frame):
        if not isinstance(frame, DecodedAudioFrame):
            raise ValueError('decoder returned an invalid audio frame')
        if frame.identity != self.identity:
            raise ValueError('decoder returned stale-generation PCM')
        if (not _valid_int64(frame.pts) or
                not _valid_time_base(frame.time_base_num, frame.time_base_den)):
            raise ValueError('decoder frame has invalid PTS or time base')
        if (type(frame.sample_rate) is not int or frame.sample_rate != self.sample_rate or
                type(frame.channels) is not int or frame.channels != self.channels):
            raise ValueError('decoder output format differs from the session format')
        if (type(frame.sample_count) is not int or
                not 1 <= frame.sample_count <= MAX_DECODED_SAMPLES_PER_FRAME):
            raise ValueError('decoder sample count is outside bounds')
        expected_bytes = frame.sample_count * self.channels * 4
        if not isinstance(frame.pcm_f32le, bytes) or len(frame.pcm_f32le) != expected_bytes:
            raise ValueError('decoder PCM byte count does not match sample count')
        if not all(math.isfinite(value) for (value,) in
                   struct.iter_unpack('<f', frame.pcm_f32le)):
            raise ValueError('decoder returned non-finite float PCM')

        frame_time = Fraction(frame.pts * frame.time_base_num,
                              frame.time_base_den)
        origin_time = Fraction(self.origin_pts * self.time_base_num,
                               self.time_base_den)
        scaled_offset = (frame_time - origin_time) * self.sample_rate
        if scaled_offset.denominator != 1 or scaled_offset.numerator < 0:
            raise ValueError('decoded PTS does not map to an exact generation sample')
        sample_offset = scaled_offset.numerator
        sample_end = sample_offset + frame.sample_count
        if sample_end > MAX_SAMPLE_OFFSET:
            raise ValueError('decoded sample range exceeds the generation bound')
        with self._condition:
            if (self._last_output_end_sample is not None and
                    sample_offset < self._last_output_end_sample):
                raise ValueError('decoded PTS overlaps or regresses within the generation')
            self._last_output_end_sample = sample_end
        return MappedPcmBlock(
            identity=self.identity,
            sample_offset=sample_offset,
            sample_count=frame.sample_count,
            pcm_f32le=frame.pcm_f32le,
            decoder_pts=frame.pts,
            decoder_time_base_num=frame.time_base_num,
            decoder_time_base_den=frame.time_base_den,
        )

    def _fail_locked(self, error):
        if self._failure is None:
            self._failure = error
        self._cancel_requested = True
        if self._state is not DecodeSessionState.QUARANTINED:
            self._state = DecodeSessionState.FAILED
        self._clear_queues_locked()
        self._condition.notify_all()

    def _clear_queues_locked(self):
        self._packets.clear()
        self._queued_bytes = 0
        self._clear_output_locked()

    def _clear_output_locked(self):
        self._output.clear()
        self._output_bytes = 0

    def _is_terminal_locked(self):
        return self._state in (
            DecodeSessionState.COMPLETED,
            DecodeSessionState.CANCELLED,
            DecodeSessionState.FAILED,
            DecodeSessionState.QUARANTINED,
        )


__all__ = [
    'CHANNELS',
    'DecodeSessionState',
    'DecodedAudioFrame',
    'DecoderGeneration',
    'MappedPcmBlock',
    'SAMPLE_RATE',
    'SAMPLES_PER_AC3_FRAME',
    'TimedAc3Packet',
    'TimestampedDecodeSession',
    'TimestampedDecoder',
]
