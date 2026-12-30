"""Bounded host-only AC-3 timestamp-preserving decoder experiment.

This utility is intentionally disconnected from StagedReceiver, LiveAc3Sink,
and every audio endpoint. It accepts bounded records containing validated AC-3
syncframes, remuxes them into NUT with an explicit packet timestamp map, then
checks remux packets, decoded frame offsets, and raw-vs-remux PCM. It does not
measure decoder priming, resampler delay, real-time submission, or acoustics.
"""
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
import json
import hashlib
import math
from pathlib import Path
import subprocess
import struct
import threading
import time

from quest_audio_receiver import BITRATES, MAX_RECORD, UNKNOWN_TS, validate_ac3

SAMPLE_RATE = 48_000
SAMPLES_PER_AC3_FRAME = 1_536
MAX_RECORDS = 64
MAX_DECODED_FRAMES = 256
PCM_BYTES_PER_FRAME = SAMPLES_PER_AC3_FRAME * 6 * 4
MAX_RAW_PCM_CHUNK_BYTES = PCM_BYTES_PER_FRAME * MAX_DECODED_FRAMES


@dataclass(frozen=True)
class TimestampedAc3Record:
    data: bytes
    route_epoch: int
    generation: int
    pts: int
    time_base_num: int
    time_base_den: int


@dataclass(frozen=True)
class DecodedAc3Frame:
    input_pts: int
    output_pts: int
    output_time_base_num: int
    output_time_base_den: int
    sample_frames: int
    sample_offset: int
    raw_pcm_sha256: str


@dataclass(frozen=True)
class MappedRawPcmFrame:
    """Lab-only FIFO mapping result; not a device or presentation timestamp."""
    route_epoch: int
    generation: int
    input_pts: int
    sample_offset: int
    pcm: bytes


@dataclass(frozen=True)
class TimelinePcmFrame:
    """Lab-only timeline slot; silence slots are explicit zero PCM, not decoded data."""
    route_epoch: int
    generation: int
    sample_offset: int
    sample_frames: int
    pcm: bytes
    source_input_pts: int | None
    is_silence: bool


@dataclass(frozen=True)
class RawAc3GenerationResult:
    """Evidence-bearing result for one successfully EOF-drained raw decoder."""
    pre_eof_frame_count: int
    frames: tuple
    route_epoch: int
    generation: int
    time_base_num: int
    time_base_den: int
    origin_pts: int
    input_eof: bool
    decoder_exit_code: int

    def __iter__(self):
        """Preserve the lab harness's historical two-value unpacking contract."""
        yield self.pre_eof_frame_count
        yield self.frames


class RawAc3PcmFifoMapper:
    """Bounded, generation-local experiment for raw FFmpeg PCM FIFO mapping.

    Each instance belongs to exactly one decoder process and one route/generation.
    The caller admits a validated encoded record before feeding it to FFmpeg, then
    sends stdout bytes tagged with that process's immutable ``decoder_token``.
    This maps only complete 1536-sample, six-channel float frames in FIFO order.
    It is disconnected from LiveAc3Sink and is not a general priming/resampler
    guarantee, playback scheduler, endpoint clock, or acoustic timestamp.
    """

    def __init__(self, max_pending_frames=MAX_DECODED_FRAMES):
        if (type(max_pending_frames) is not int or
                not 1 <= max_pending_frames <= MAX_DECODED_FRAMES):
            raise ValueError('invalid pending-frame bound')
        self.max_pending_frames = max_pending_frames
        self._lock = threading.Lock()
        self._decoder_token = None
        self._time_base = None
        self._origin_pts = None
        self._last_packet_pts = None
        self._last_end_sample = None
        self._records = []
        self._admitted_frame_count = 0
        self._expected = deque()
        self._partial_pcm = bytearray()
        self._input_eof = False
        self._decoder_eof = False
        self._failed = False
        self._mapped_frames = 0

    @property
    def decoder_token(self):
        with self._lock:
            return self._decoder_token

    @property
    def pending_frames(self):
        with self._lock:
            return len(self._expected)

    @property
    def mapped_frames(self):
        with self._lock:
            return self._mapped_frames

    def _check_token_locked(self, decoder_token):
        if (not isinstance(decoder_token, tuple) or len(decoder_token) != 2 or
                any(type(value) is not int or value <= 0
                    for value in decoder_token)):
            raise ValueError('invalid decoder generation token')
        if self._decoder_token is None or decoder_token != self._decoder_token:
            raise RuntimeError('PCM belongs to a different decoder generation')
        if self._failed:
            raise RuntimeError('raw PCM mapper failed')

    def admit_record(self, record):
        """Reserve one record's per-frame stamps before its bytes reach FFmpeg."""
        if self._failed:
            raise RuntimeError('raw PCM mapper failed')
        if self._input_eof:
            raise RuntimeError('cannot admit encoded data after decoder input EOF')
        token = (record.route_epoch, record.generation)
        time_base = (record.time_base_num, record.time_base_den)

        with self._lock:
            if self._failed:
                raise RuntimeError('raw PCM mapper failed')
            if self._input_eof:
                raise RuntimeError('cannot admit encoded data after decoder input EOF')
            if self._decoder_token is not None and token != self._decoder_token:
                raise ValueError('route or generation changed; create a fresh decoder mapper')
            if self._time_base is not None and time_base != self._time_base:
                raise ValueError('time base changed; create a fresh decoder mapper')
            expanded = _validated_timestamped_frames((*self._records, record))
            new_stamps = expanded[self._admitted_frame_count:]
            if len(self._expected) + len(new_stamps) > self.max_pending_frames:
                raise ValueError('pending decoded-frame map exceeds its bound')

            origin_pts = record.pts if self._origin_pts is None else self._origin_pts
            scaled = ((record.pts - origin_pts) * record.time_base_num * SAMPLE_RATE)
            if scaled % record.time_base_den:
                raise ValueError('packet PTS does not land on an exact output sample')
            packet_offset = scaled // record.time_base_den
            if packet_offset % SAMPLES_PER_AC3_FRAME:
                raise ValueError('packet PTS is not aligned to an AC-3 frame boundary')
            if (self._last_packet_pts is not None and
                    record.pts <= self._last_packet_pts):
                raise ValueError('packet PTS must strictly increase')
            if (self._last_end_sample is not None and
                    packet_offset < self._last_end_sample):
                raise ValueError('packet PTS overlaps the preceding AC-3 frame')

            stamps = tuple(MappedRawPcmFrame(
                route_epoch=record.route_epoch,
                generation=record.generation,
                input_pts=input_pts,
                sample_offset=local_offset,
                pcm=b'',
            ) for _encoded_frame, input_pts, local_offset in new_stamps)
            frame_count = len(stamps)
            end_sample = packet_offset + frame_count * SAMPLES_PER_AC3_FRAME
            if self._decoder_token is None:
                self._decoder_token = token
                self._time_base = time_base
                self._origin_pts = origin_pts
            self._last_packet_pts = record.pts
            self._last_end_sample = end_sample
            self._records.append(record)
            self._admitted_frame_count += frame_count
            self._expected.extend(stamps)

    def push_pcm_bytes(self, decoder_token, data):
        """Map bounded arbitrary stdout chunks into complete AC-3-sized frames."""
        if not isinstance(data, bytes) or len(data) > MAX_RAW_PCM_CHUNK_BYTES:
            raise ValueError('raw PCM chunk is outside the experiment bound')
        mapped = []
        with self._lock:
            self._check_token_locked(decoder_token)
            if self._decoder_eof:
                raise RuntimeError('decoder PCM arrived after EOF')
            position = 0
            while position < len(data):
                count = min(PCM_BYTES_PER_FRAME - len(self._partial_pcm),
                            len(data) - position)
                self._partial_pcm.extend(data[position:position + count])
                position += count
                if len(self._partial_pcm) != PCM_BYTES_PER_FRAME:
                    continue
                if not self._expected:
                    self._failed = True
                    raise RuntimeError('decoder produced PCM without an admitted AC-3 frame')
                if not all(math.isfinite(value) for (value,) in
                           struct.iter_unpack('<f', self._partial_pcm)):
                    self._failed = True
                    raise ValueError('decoder produced non-finite float PCM')
                stamp = self._expected.popleft()
                mapped.append(MappedRawPcmFrame(
                    route_epoch=stamp.route_epoch,
                    generation=stamp.generation,
                    input_pts=stamp.input_pts,
                    sample_offset=stamp.sample_offset,
                    pcm=bytes(self._partial_pcm),
                ))
                self._partial_pcm.clear()
                self._mapped_frames += 1
        return tuple(mapped)

    def mark_input_eof(self, decoder_token):
        """Fence further encoded admissions; decoder output may still be flushed."""
        with self._lock:
            self._check_token_locked(decoder_token)
            if self._input_eof:
                raise RuntimeError('decoder input EOF was already marked')
            self._input_eof = True

    def finish_decoder(self, decoder_token):
        """Require EOF flush to account for every admitted PCM frame exactly once."""
        with self._lock:
            self._check_token_locked(decoder_token)
            if not self._input_eof:
                raise RuntimeError('decoder input must reach EOF before decoder finish')
            if self._partial_pcm:
                self._failed = True
                raise RuntimeError('decoder EOF left a partial interleaved PCM frame')
            if self._expected:
                self._failed = True
                raise RuntimeError(
                    f'decoder EOF left {len(self._expected)} admitted AC-3 frames unmapped')
            self._decoder_eof = True
            return self._mapped_frames


def project_generation_pcm_timeline(generation_result, *,
                                    max_output_frames=MAX_DECODED_FRAMES):
    """Project one complete lab decoder generation onto a sample timeline.

    Frame-aligned PTS gaps become explicit zero-PCM slots. Overlap, mixed route or
    generation identity, missing generation origin, malformed PCM, and projections
    beyond ``max_output_frames`` fail closed. Call only after the generation-local
    mapper has completed graceful EOF. This is a bounded candidate gap policy for
    host experiments, not a production sink policy or a real-time guarantee.
    """
    if not isinstance(generation_result, RawAc3GenerationResult):
        raise ValueError('completed raw decoder generation result is required')
    mapped_frames = generation_result.frames
    if (generation_result.input_eof is not True or
            type(generation_result.decoder_exit_code) is not int or
            generation_result.decoder_exit_code != 0):
        raise ValueError('raw decoder generation did not complete cleanly at EOF')
    if (type(generation_result.pre_eof_frame_count) is not int or
            not 0 <= generation_result.pre_eof_frame_count <= MAX_DECODED_FRAMES or
            type(generation_result.route_epoch) is not int or
            generation_result.route_epoch <= 0 or
            type(generation_result.generation) is not int or
            generation_result.generation <= 0 or
            type(generation_result.time_base_num) is not int or
            type(generation_result.time_base_den) is not int or
            not 1 <= generation_result.time_base_num <= 1_000_000_000 or
            not 1 <= generation_result.time_base_den <= 1_000_000_000 or
            type(generation_result.origin_pts) is not int or
            generation_result.origin_pts == UNKNOWN_TS or
            not isinstance(mapped_frames, tuple) or
            not 1 <= len(mapped_frames) <= MAX_DECODED_FRAMES or
            generation_result.pre_eof_frame_count > len(mapped_frames)):
        raise ValueError('mapped frame count outside timeline projection bound')
    if (type(max_output_frames) is not int or
            not 1 <= max_output_frames <= MAX_DECODED_FRAMES):
        raise ValueError('invalid timeline projection bound')

    first = mapped_frames[0]
    if (not isinstance(first, MappedRawPcmFrame) or
            type(first.route_epoch) is not int or first.route_epoch <= 0 or
            type(first.generation) is not int or first.generation <= 0):
        raise ValueError('invalid mapped-frame route or generation')
    token = (first.route_epoch, first.generation)
    if token != (generation_result.route_epoch, generation_result.generation):
        raise ValueError('mapped PCM identity differs from completed decoder generation')
    projected = []
    next_sample_offset = 0
    last_input_pts = None
    silence_pcm = bytes(PCM_BYTES_PER_FRAME)

    for frame in mapped_frames:
        if (not isinstance(frame, MappedRawPcmFrame) or
                (frame.route_epoch, frame.generation) != token or
                type(frame.route_epoch) is not int or
                type(frame.generation) is not int or
                type(frame.input_pts) is not int or frame.input_pts == UNKNOWN_TS or
                type(frame.sample_offset) is not int or frame.sample_offset < 0 or
                not isinstance(frame.pcm, bytes) or
                len(frame.pcm) != PCM_BYTES_PER_FRAME):
            raise ValueError('invalid or mixed-generation mapped PCM frame')
        if last_input_pts is not None and frame.input_pts <= last_input_pts:
            raise ValueError('mapped source PTS must strictly increase')
        if not all(math.isfinite(value) for (value,) in
                   struct.iter_unpack('<f', frame.pcm)):
            raise ValueError('mapped PCM frame contains non-finite samples')
        if frame.sample_offset % SAMPLES_PER_AC3_FRAME:
            raise ValueError('mapped PCM frame is not AC-3 sample aligned')
        pts_delta = frame.input_pts - generation_result.origin_pts
        scaled_pts = pts_delta * generation_result.time_base_num * SAMPLE_RATE
        if (pts_delta < 0 or scaled_pts % generation_result.time_base_den or
                scaled_pts // generation_result.time_base_den != frame.sample_offset):
            raise ValueError('mapped source PTS disagrees with its PCM sample offset')
        if frame.sample_offset < next_sample_offset:
            raise ValueError('mapped PCM frames overlap or regress')
        if not projected and frame.sample_offset != 0:
            raise ValueError('first mapped PCM frame must start at generation origin')

        gap_frames = ((frame.sample_offset - next_sample_offset)
                      // SAMPLES_PER_AC3_FRAME)
        if len(projected) + gap_frames + 1 > max_output_frames:
            raise ValueError('PCM timeline projection exceeds its frame bound')
        for _ in range(gap_frames):
            projected.append(TimelinePcmFrame(
                route_epoch=token[0],
                generation=token[1],
                sample_offset=next_sample_offset,
                sample_frames=SAMPLES_PER_AC3_FRAME,
                pcm=silence_pcm,
                source_input_pts=None,
                is_silence=True,
            ))
            next_sample_offset += SAMPLES_PER_AC3_FRAME
        projected.append(TimelinePcmFrame(
            route_epoch=token[0],
            generation=token[1],
            sample_offset=frame.sample_offset,
            sample_frames=SAMPLES_PER_AC3_FRAME,
            pcm=frame.pcm,
            source_input_pts=frame.input_pts,
            is_silence=False,
        ))
        next_sample_offset = frame.sample_offset + SAMPLES_PER_AC3_FRAME
        last_input_pts = frame.input_pts

    return tuple(projected)


def decode_raw_ac3_generation(records, *, ffmpeg, timeout=30.0,
                              output_quiet_seconds=0.2):
    """Run one bounded raw-stdin decoder generation and map its ordered PCM.

    The returned pre-EOF count is an observation for this invocation only. The
    decoder is kept open until stdout has been quiet for the caller-specified
    bounded interval after all encoded input was written; then stdin is closed,
    stdout is drained to process exit, and EOF must account for every admitted
    AC-3 frame. A fresh invocation (and mapper) is required after any reset.
    """
    timestamped_frames = _validated_timestamped_frames(records)
    if (type(timeout) not in (int, float) or not 0 < timeout <= 30 or
            type(output_quiet_seconds) not in (int, float) or
            not 0.01 <= output_quiet_seconds <= 2.0):
        raise ValueError('invalid raw decoder experiment timeout')
    mapper = RawAc3PcmFifoMapper(max_pending_frames=max(
        len(timestamped_frames), 1))
    first = records[0]
    decoder_token = (first.route_epoch, first.generation)
    for record in records:
        mapper.admit_record(record)

    process = subprocess.Popen(
        [str(ffmpeg), '-nostdin', '-v', 'error', '-probesize', '32',
         '-analyzeduration', '0', '-f', 'ac3', '-i', 'pipe:0', '-f', 'f32le',
         '-acodec', 'pcm_f32le', '-flush_packets', '1', 'pipe:1'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, bufsize=0)
    condition = threading.Condition()
    mapped_frames = []
    reader_errors = []
    last_output_time = None
    stdout_eof = threading.Event()
    feed_state = {'done': False, 'completed_at': None, 'errors': []}

    def read_output():
        nonlocal last_output_time
        try:
            while True:
                data = process.stdout.read(8192)
                if not data:
                    break
                mapped = mapper.push_pcm_bytes(decoder_token, data)
                with condition:
                    mapped_frames.extend(mapped)
                    last_output_time = time.monotonic()
                    condition.notify_all()
        except Exception as exc:
            with condition:
                reader_errors.append(exc)
                condition.notify_all()
        finally:
            stdout_eof.set()
            with condition:
                condition.notify_all()

    reader = threading.Thread(target=read_output, name='q3-raw-pcm-reader',
                              daemon=True)
    reader.start()

    def feed_input():
        try:
            for record in records:
                view = memoryview(record.data)
                while view:
                    written = process.stdin.write(view)
                    if not written:
                        raise OSError('decoder stdin closed before encoded input was written')
                    view = view[written:]
            process.stdin.flush()
        except Exception as exc:
            with condition:
                feed_state['errors'].append(exc)
        finally:
            with condition:
                feed_state['completed_at'] = time.monotonic()
                feed_state['done'] = True
                condition.notify_all()

    feeder = threading.Thread(target=feed_input, name='q3-raw-ac3-feeder',
                              daemon=True)
    feeder.start()
    started_at = time.monotonic()
    try:
        with condition:
            while True:
                if reader_errors:
                    raise RuntimeError('raw decoder PCM reader failed') from reader_errors[0]
                if feed_state['errors']:
                    raise RuntimeError('raw decoder input feeder failed') from feed_state['errors'][0]
                if stdout_eof.is_set():
                    raise RuntimeError('raw decoder stdout ended before input EOF')
                if not feed_state['done']:
                    remaining = timeout - (time.monotonic() - started_at)
                    if remaining <= 0:
                        raise TimeoutError('raw decoder did not consume bounded encoded input')
                    condition.wait(min(0.02, remaining))
                    continue
                now = time.monotonic()
                quiet_since = (last_output_time if last_output_time is not None
                               else feed_state['completed_at'])
                if now - quiet_since >= output_quiet_seconds:
                    pre_eof_count = len(mapped_frames)
                    break
                remaining = timeout - (now - started_at)
                if remaining <= 0:
                    raise TimeoutError('raw decoder did not reach its pre-EOF quiet boundary')
                condition.wait(min(0.02, remaining,
                                   max(0.001, output_quiet_seconds - (now - quiet_since))))

        mapper.mark_input_eof(decoder_token)
        process.stdin.close()
        remaining = timeout - (time.monotonic() - started_at)
        if remaining <= 0:
            raise TimeoutError('raw decoder experiment timed out before EOF flush')
        return_code = process.wait(timeout=remaining)
        remaining = timeout - (time.monotonic() - started_at)
        reader.join(timeout=max(0.0, remaining))
        if reader.is_alive() or not stdout_eof.is_set():
            raise TimeoutError('raw decoder stdout did not finish after process exit')
        if reader_errors:
            raise RuntimeError('raw decoder PCM reader failed') from reader_errors[0]
        if return_code != 0:
            raise RuntimeError(f'raw decoder exited unsuccessfully: {return_code}')
        mapped_count = mapper.finish_decoder(decoder_token)
        if mapped_count != len(timestamped_frames):
            raise AssertionError('raw PCM mapper count differs from admitted AC-3 frames')
        if len(mapped_frames) != mapped_count:
            raise AssertionError('raw PCM reader count differs from mapper EOF count')
        return RawAc3GenerationResult(
            pre_eof_frame_count=pre_eof_count,
            frames=tuple(mapped_frames),
            route_epoch=decoder_token[0],
            generation=decoder_token[1],
            time_base_num=first.time_base_num,
            time_base_den=first.time_base_den,
            origin_pts=first.pts,
            input_eof=True,
            decoder_exit_code=return_code,
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()
        if reader.is_alive():
            reader.join(timeout=1)
        if feeder.is_alive():
            feeder.join(timeout=1)


def _split_ac3_frames(data):
    frame_count = validate_ac3(data)
    frames = []
    position = 0
    while position < len(data):
        frame_size = BITRATES[(data[position + 4] & 63) // 2] * 4
        frames.append(data[position:position + frame_size])
        position += frame_size
    if len(frames) != frame_count or position != len(data):
        raise ValueError('AC-3 record could not be split at validated frame boundaries')
    return frames


def _validated_timestamped_frames(records):
    if not isinstance(records, (tuple, list)) or not 1 <= len(records) <= MAX_RECORDS:
        raise ValueError('record count outside bounded experiment')
    if not all(isinstance(record, TimestampedAc3Record) for record in records):
        raise ValueError('invalid timestamped AC-3 record')
    first = records[0]
    if (type(first.route_epoch) is not int or first.route_epoch <= 0 or
            type(first.generation) is not int or first.generation <= 0 or
            type(first.pts) is not int or first.pts == UNKNOWN_TS or
            type(first.time_base_num) is not int or
            type(first.time_base_den) is not int or
            not 1 <= first.time_base_num <= 1_000_000_000 or
            not 1 <= first.time_base_den <= 1_000_000_000):
        raise ValueError('invalid route, generation, PTS, or time base')

    packet_offsets = []
    record_frames = []
    for index, record in enumerate(records):
        if (type(record.route_epoch) is not int or record.route_epoch != first.route_epoch or
                type(record.generation) is not int or record.generation != first.generation or
                type(record.pts) is not int or record.pts == UNKNOWN_TS or
                type(record.time_base_num) is not int or record.time_base_num != first.time_base_num or
                type(record.time_base_den) is not int or record.time_base_den != first.time_base_den):
            raise ValueError('generation, route epoch, or time base changed within decode batch')
        if (not isinstance(record.data, bytes) or not record.data or
                len(record.data) > MAX_RECORD):
            raise ValueError('record size outside protocol bound')
        frames = _split_ac3_frames(record.data)
        record_frames.append(frames)
        if index and record.pts <= records[index - 1].pts:
            raise ValueError('packet PTS must strictly increase in this decode experiment')
        scaled = ((record.pts - first.pts) * first.time_base_num * SAMPLE_RATE)
        if scaled % first.time_base_den:
            raise ValueError('packet PTS does not land on an exact output sample')
        packet_offset = scaled // first.time_base_den
        if packet_offset % SAMPLES_PER_AC3_FRAME:
            raise ValueError('packet PTS is not aligned to an AC-3 frame boundary')
        packet_offsets.append(packet_offset)

    cadence_ticks = Fraction(
        SAMPLES_PER_AC3_FRAME * first.time_base_den,
        first.time_base_num * SAMPLE_RATE)
    if cadence_ticks.denominator != 1:
        raise ValueError('time base cannot represent one AC-3 frame exactly')
    if sum(len(frames) for frames in record_frames) > MAX_DECODED_FRAMES:
        raise ValueError('decoded frame count exceeds experiment bound')
    if packet_offsets[0] != 0:
        raise AssertionError('first sample offset must be normalized to zero')
    for index in range(1, len(records)):
        previous_end = (packet_offsets[index - 1]
                        + len(record_frames[index - 1]) * SAMPLES_PER_AC3_FRAME)
        current = packet_offsets[index]
        if current < previous_end:
            raise ValueError('packet PTS overlaps the preceding AC-3 frame')

    expanded = []
    cadence_pts = cadence_ticks.numerator
    for record, packet_offset, frames in zip(records, packet_offsets, record_frames):
        for frame_index, frame in enumerate(frames):
            expanded.append((
                frame,
                record.pts + frame_index * cadence_pts,
                packet_offset + frame_index * SAMPLES_PER_AC3_FRAME,
            ))
    return tuple(expanded)


def _sample_offsets_to_setts_expression(sample_offsets, *, source_time_base_num,
                                        source_time_base_den):
    """Build packet-index PTS/DTS expression in the 48 kHz sample clock."""
    if (not isinstance(sample_offsets, (tuple, list)) or
            not 1 <= len(sample_offsets) <= MAX_DECODED_FRAMES or
            any(type(offset) is not int or offset < 0 or
                offset % SAMPLES_PER_AC3_FRAME for offset in sample_offsets)):
        raise ValueError('invalid sample-offset sequence for timestamp remux')
    if (type(source_time_base_num) is not int or source_time_base_num <= 0 or
            type(source_time_base_den) is not int or source_time_base_den <= 0):
        raise ValueError('invalid source time base for timestamp remux')
    if any(right <= left for left, right in zip(sample_offsets, sample_offsets[1:])):
        raise ValueError('sample offsets must strictly increase in timestamp remux')

    for offset in sample_offsets:
        source_delta = Fraction(offset * source_time_base_den,
                                SAMPLE_RATE * source_time_base_num)
        if source_delta.denominator != 1:
            raise ValueError('sample offset is not exact in source time base')

    terms = [f'N*{SAMPLES_PER_AC3_FRAME}']
    for packet_index, (left, right) in enumerate(zip(sample_offsets, sample_offsets[1:]), 1):
        gap = right - left - SAMPLES_PER_AC3_FRAME
        if gap:
            terms.append(f'gte(N\\,{packet_index})*{gap}')
    return '+'.join(terms)


def decode_timestamped_ac3_generation(records, *, ffmpeg, ffprobe, work_dir):
    """Timestamp-remux and decode one bounded generation.

    ``setts`` assigns packet timestamps from exact generation-local sample
    offsets. Verify remux packet timing, decoded frame timing, and raw-vs-remux
    PCM equality. A fresh work directory is required for each reset.
    """
    timestamped_frames = _validated_timestamped_frames(records)
    directory = Path(work_dir)
    if not directory.is_dir() or any(directory.iterdir()):
        raise ValueError('work directory must exist and be empty')

    encoded = directory / 'packets.ac3'
    encoded.write_bytes(b''.join(item[0] for item in timestamped_frames))
    sample_offsets = [item[2] for item in timestamped_frames]
    setts_expression = _sample_offsets_to_setts_expression(
        sample_offsets,
        source_time_base_num=records[0].time_base_num,
        source_time_base_den=records[0].time_base_den)
    setts = (f'setts=pts={setts_expression}:dts={setts_expression}:'
             f'duration={SAMPLES_PER_AC3_FRAME}:time_base=1/{SAMPLE_RATE}:prescale=1')
    remux = directory / 'timestamped.nut'
    subprocess.run(
        [str(ffmpeg), '-v', 'error', '-f', 'ac3', '-i', str(encoded),
         '-map', '0:a:0', '-c:a', 'copy', '-bsf:a', setts, '-f', 'nut', str(remux)],
        capture_output=True, check=True, timeout=30, cwd=directory)

    packet_probe = subprocess.run(
        [str(ffprobe), '-v', 'error', '-select_streams', 'a:0', '-show_streams',
         '-show_packets', '-show_entries',
         'stream=time_base:packet=pts,dts,duration', '-of', 'json', str(remux)],
        capture_output=True, check=True, timeout=30, cwd=directory)
    packet_result = json.loads(packet_probe.stdout)
    streams = packet_result.get('streams', [])
    packets = packet_result.get('packets', [])
    if len(streams) != 1 or len(packets) != len(timestamped_frames):
        raise RuntimeError('timestamp remux packet count differs from admitted AC-3 frame count')
    remux_time_base = Fraction(streams[0]['time_base'])
    if remux_time_base != Fraction(1, SAMPLE_RATE):
        raise RuntimeError('timestamp remux time base is not the 48 kHz sample clock')

    remux_offsets = []
    remux_packets = []
    for packet in packets:
        pts, dts, duration = packet.get('pts'), packet.get('dts'), packet.get('duration')
        if pts is None or dts is None or duration is None:
            raise RuntimeError('timestamp remux packet lacks PTS/DTS/duration')
        pts, dts, duration = int(pts), int(dts), int(duration)
        if pts != dts or duration != SAMPLES_PER_AC3_FRAME:
            raise RuntimeError('timestamp remux packet order or duration changed')
        remux_offsets.append(pts)
        remux_packets.append({'pts': pts, 'dts': dts, 'duration': duration})
    if remux_offsets != sample_offsets:
        raise RuntimeError(
            f'timestamp remux offsets differ: expected={sample_offsets}, actual={remux_offsets}')

    raw_encoded = b''.join(item[0] for item in timestamped_frames)
    raw_pcm = subprocess.run(
        [str(ffmpeg), '-v', 'error', '-xerror', '-probesize', '32',
         '-analyzeduration', '0', '-f', 'ac3', '-i', 'pipe:0',
         '-acodec', 'pcm_f32le', '-flush_packets', '1', '-f', 'f32le', 'pipe:1'],
        input=raw_encoded, capture_output=True, check=True, timeout=30, cwd=directory)
    remux_pcm = subprocess.run(
        [str(ffmpeg), '-v', 'error', '-xerror', '-i', str(remux), '-map', '0:a:0',
         '-acodec', 'pcm_f32le', '-f', 'f32le', 'pipe:1'],
        capture_output=True, check=True, timeout=30, cwd=directory)
    frame_bytes = PCM_BYTES_PER_FRAME
    expected_bytes = len(timestamped_frames) * frame_bytes
    if len(raw_pcm.stdout) != expected_bytes or len(remux_pcm.stdout) != expected_bytes:
        raise RuntimeError('raw/remux PCM byte count differs from admitted frame count')
    pcm_hashes = []
    for index in range(len(timestamped_frames)):
        begin = index * frame_bytes
        end = begin + frame_bytes
        raw_frame = raw_pcm.stdout[begin:end]
        remux_frame = remux_pcm.stdout[begin:end]
        if raw_frame != remux_frame:
            raise RuntimeError(f'raw and timestamp-remux PCM differ at frame {index}')
        pcm_hashes.append(hashlib.sha256(raw_frame).hexdigest())

    decoded_container = directory / 'decoded.nut'
    subprocess.run(
        [str(ffmpeg), '-v', 'error', '-i', str(remux), '-map', '0:a:0',
         '-acodec', 'pcm_f32le', '-f', 'nut', str(decoded_container)],
        capture_output=True, check=True, timeout=30, cwd=directory)
    decoded_probe = subprocess.run(
        [str(ffprobe), '-v', 'error', '-select_streams', 'a:0', '-show_streams',
         '-show_frames', '-show_entries',
         'stream=time_base,sample_rate:frame=pts,best_effort_timestamp,nb_samples',
         '-of', 'json', str(decoded_container)],
        capture_output=True, check=True, timeout=30, cwd=directory)
    decoded_result = json.loads(decoded_probe.stdout)
    decoded_streams = decoded_result.get('streams', [])
    decoded_frames = decoded_result.get('frames', [])
    if len(decoded_streams) != 1 or len(decoded_frames) != len(timestamped_frames):
        raise RuntimeError('decoded remux frame count differs from admitted AC-3 frame count')
    if decoded_streams[0].get('sample_rate') != str(SAMPLE_RATE):
        raise RuntimeError('decoded remux sample rate changed')
    output_time_base = Fraction(decoded_streams[0]['time_base'])

    results = []
    for timestamped, expected_offset, packet, frame, pcm_hash in zip(
            timestamped_frames, sample_offsets, remux_packets, decoded_frames, pcm_hashes):
        _, input_pts, _ = timestamped
        frame_pts = frame.get('best_effort_timestamp', frame.get('pts'))
        if frame_pts is None:
            raise RuntimeError('decoded frame has no presentation timestamp')
        output_pts = int(frame_pts)
        sample_count = int(frame['nb_samples'])
        actual_offset = Fraction(output_pts) * output_time_base * SAMPLE_RATE
        if sample_count != SAMPLES_PER_AC3_FRAME or actual_offset.denominator != 1:
            raise RuntimeError('decoded remux frame sample count/timestamp is not exact')
        if actual_offset.numerator != expected_offset or packet['pts'] != expected_offset:
            raise RuntimeError('decoded/remux PTS disagrees with admitted sample offset')
        results.append(DecodedAc3Frame(
            input_pts=input_pts,
            output_pts=output_pts,
            output_time_base_num=output_time_base.numerator,
            output_time_base_den=output_time_base.denominator,
            sample_frames=sample_count,
            sample_offset=expected_offset,
            raw_pcm_sha256=pcm_hash,
        ))
    return tuple(results)


__all__ = [
    'DecodedAc3Frame',
    'MappedRawPcmFrame',
    'RawAc3GenerationResult',
    'RawAc3PcmFifoMapper',
    'TimestampedAc3Record',
    'TimelinePcmFrame',
    'decode_raw_ac3_generation',
    'decode_timestamped_ac3_generation',
    'project_generation_pcm_timeline',
]