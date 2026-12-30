"""Private PyAV adapter for the ticketed live Quest-to-WASAPI route.

The default PortAudio ticketed pipeline constructs this decoder lazily on the
generation-owned queue worker. It decodes timestamped AC-3 packets, resamples
to packed float32 5.1(side) at 48 kHz, and rejects PTS, layout or continuity
changes before they reach the scheduled output queue. It does not open or
control the endpoint; endpoint scheduling and cancellation fences live in the
route/output modules. Host tests and fixture decoding cannot prove physical
Denon audibility or channel placement.
"""

from fractions import Fraction
import importlib
import importlib.util
import os
from pathlib import Path
import threading
from typing import Iterable

from timestamped_decode_session import (
    CHANNELS,
    DecodedAudioFrame,
    DecoderGeneration,
    SAMPLE_RATE,
    SAMPLES_PER_AC3_FRAME,
    TimedAc3Packet,
)
from quest_audio_receiver import BITRATES, UNKNOWN_TS, validate_ac3


_PYAV_DLL_DIRECTORY_LOCK = threading.Lock()
_PYAV_DLL_DIRECTORY_HANDLES = {}


def _timestamp_to_sample_position(value, time_base_num, time_base_den, field):
    if (type(value) is not int or not -(1 << 63) <= value < (1 << 63) or
            type(time_base_num) is not int or not 1 <= time_base_num <= 1_000_000_000 or
            type(time_base_den) is not int or not 1 <= time_base_den <= 1_000_000_000):
        raise ValueError(f'{field} timestamp or time base is invalid')
    numerator = value * time_base_num * SAMPLE_RATE
    if numerator % time_base_den:
        raise ValueError(f'{field} is not exactly representable on the AC-3 sample grid')
    sample_position = numerator // time_base_den
    if not -(1 << 63) <= sample_position < (1 << 63):
        raise ValueError(f'{field} exceeds the signed 64-bit sample clock')
    return sample_position


def _ac3_frame_spans(data, frame_count):
    offset = 0
    for _ in range(frame_count):
        if len(data) - offset < 5:
            raise ValueError('AC-3 record ended while splitting syncframes')
        bitrate_code = (data[offset + 4] & 63) // 2
        frame_size = BITRATES[bitrate_code] * 4
        end = offset + frame_size
        if frame_size <= 0 or end > len(data):
            raise ValueError('AC-3 record ended inside a syncframe')
        yield offset, end
        offset = end
    if offset != len(data):
        raise ValueError('AC-3 syncframe count did not consume the full record')


def _import_pyav_module(module_name='av'):
    """Import PyAV with only its colocated wheel DLL bundle registered.

    Windows PyAV wheels place native dependencies in a sibling ``av.libs``
    directory. Register that directory before importing the extension and keep
    the handle alive for the process lifetime. Do not register a whole Conda
    ``Library/bin`` directory here: it can provide same-named DLLs with a
    different export set.
    """
    if module_name != 'av':
        raise ValueError('the timestamped decoder only supports the av module')
    if os.name == 'nt' and hasattr(os, 'add_dll_directory'):
        try:
            spec = importlib.util.find_spec('av')
        except (ImportError, ValueError):
            spec = None
        origin = getattr(spec, 'origin', None)
        if origin:
            wheel_root = Path(origin).resolve().parent.parent
            dll_directory = wheel_root / 'av.libs'
            if dll_directory.is_dir():
                normalized = os.path.normcase(os.path.realpath(dll_directory))
                with _PYAV_DLL_DIRECTORY_LOCK:
                    if normalized not in _PYAV_DLL_DIRECTORY_HANDLES:
                        _PYAV_DLL_DIRECTORY_HANDLES[normalized] = (
                            os.add_dll_directory(normalized))
    return importlib.import_module(module_name)


class PyAvTimestampedDecoder:
    """Single-thread-owned PyAV AC-3 decoder plus explicit audio resampler."""

    def __init__(self, identity, *, av_module=None):
        if not isinstance(identity, DecoderGeneration):
            raise ValueError('decoder generation identity is required')
        if av_module is None:
            av_module = _import_pyav_module()
        required = ('CodecContext', 'Packet', 'AudioResampler')
        if any(not hasattr(av_module, name) for name in required):
            raise TypeError('injected module does not implement the required PyAV API')

        self.identity = identity
        self._owner_thread = threading.get_ident()
        self._closed = False
        self._flushed = False
        self._next_input_sample = None
        self._next_output_sample = None
        self._av = av_module
        self._codec = av_module.CodecContext.create('ac3', 'r')
        self._codec.thread_count = 1
        self._resampler = av_module.AudioResampler(
            format='flt', layout='5.1(side)', rate=SAMPLE_RATE, threads=1)

    def _check_owner(self):
        if threading.get_ident() != self._owner_thread:
            raise RuntimeError('PyAV decoder methods must stay on the creating worker')
        if self._closed:
            raise RuntimeError('PyAV decoder is closed')

    def decode(self, packet: TimedAc3Packet) -> Iterable[DecodedAudioFrame]:
        self._check_owner()
        if self._flushed:
            raise RuntimeError('PyAV decoder cannot accept packets after flush')
        if not isinstance(packet, TimedAc3Packet) or packet.identity != self.identity:
            raise ValueError('packet belongs to a different PyAV decoder generation')
        if not isinstance(packet.data, bytes):
            raise ValueError('AC-3 packet payload must be immutable bytes')
        frame_count = validate_ac3(packet.data)
        packet_pts = _timestamp_to_sample_position(
            packet.pts, packet.time_base_num, packet.time_base_den, 'packet PTS')
        packet_dts = (
            None if packet.dts == UNKNOWN_TS else _timestamp_to_sample_position(
                packet.dts, packet.time_base_num, packet.time_base_den, 'packet DTS'))
        frame_spans = tuple(_ac3_frame_spans(packet.data, frame_count))
        if (self._next_input_sample is not None and
                packet_pts != self._next_input_sample):
            raise ValueError(
                'compressed AC-3 input is discontinuous; reset the decoder generation')
        self._next_input_sample = (
            packet_pts + frame_count * SAMPLES_PER_AC3_FRAME)

        # A TQA2 record can contain multiple AC-3 access units. Passing that
        # concatenation as one AVPacket makes the bare CodecContext return
        # frames without reliable per-frame PTS. Normalize the record's exact
        # rational timestamps onto the 48 kHz sample clock, then submit one
        # timestamped AVPacket per validated AC-3 syncframe.
        packet_time_base = Fraction(1, SAMPLE_RATE)
        self._codec.pkt_timebase = packet_time_base

        def decode_frames():
            for frame_index, (start, end) in enumerate(frame_spans):
                av_packet = self._av.Packet(packet.data[start:end])
                av_packet.pts = packet_pts + frame_index * SAMPLES_PER_AC3_FRAME
                av_packet.dts = (
                    None if packet_dts is None else
                    packet_dts + frame_index * SAMPLES_PER_AC3_FRAME)
                av_packet.duration = SAMPLES_PER_AC3_FRAME
                av_packet.time_base = packet_time_base
                yield from self._convert_frames(self._codec.decode(av_packet))

        return decode_frames()

    def flush(self) -> Iterable[DecodedAudioFrame]:
        self._check_owner()
        if self._flushed:
            raise RuntimeError('PyAV decoder flush may be requested only once')
        self._flushed = True

        def finish():
            for block in self._convert_frames(self._codec.decode(None)):
                yield block
            delayed = self._resampler.resample(None)
            yield from self._map_resampled_frames(delayed)

        return finish()

    def _convert_frames(self, frames):
        for frame in frames:
            resampled = self._resampler.resample(frame)
            yield from self._map_resampled_frames(resampled)

    def _map_resampled_frames(self, frames):
        for frame in frames:
            if frame.pts is None or frame.time_base is None:
                raise ValueError('PyAV output frame lacks decoder-authored PTS/time base')
            if (type(frame.sample_rate) is not int or frame.sample_rate != SAMPLE_RATE
                    or type(frame.samples) is not int or frame.samples <= 0):
                raise ValueError('PyAV output frame has invalid sample rate/count')
            if (frame.layout.name != '5.1(side)'
                    or frame.layout.nb_channels != CHANNELS):
                raise ValueError('PyAV output frame is not six-channel 5.1(side)')
            if frame.format.name != 'flt' or frame.format.is_planar:
                raise ValueError('PyAV output frame is not packed float32 PCM')

            time_base = Fraction(frame.time_base)
            sample_position = _timestamp_to_sample_position(
                frame.pts, time_base.numerator, time_base.denominator,
                'decoded frame PTS')
            if (self._next_output_sample is not None and
                    sample_position != self._next_output_sample):
                raise ValueError(
                    'decoded PCM is discontinuous; reset the decoder generation')
            self._next_output_sample = sample_position + frame.samples
            pcm_bytes = bytes(frame.planes[0])
            required_bytes = frame.samples * CHANNELS * 4
            if len(pcm_bytes) < required_bytes:
                raise ValueError('PyAV packed audio plane is shorter than its sample count')
            yield DecodedAudioFrame(
                identity=self.identity,
                pts=frame.pts,
                time_base_num=time_base.numerator,
                time_base_den=time_base.denominator,
                sample_rate=frame.sample_rate,
                channels=frame.layout.nb_channels,
                sample_count=frame.samples,
                pcm_f32le=pcm_bytes[:required_bytes],
            )

    def close(self):
        self._check_owner()
        # Drop all native PyAV owners on the session worker; no cross-thread
        # context destruction or endpoint/process operation is performed here.
        self._resampler = None
        self._codec = None
        self._av = None
        self._closed = True


def pyav_decoder_factory(identity, *, av_module_loader=_import_pyav_module):
    """Return a worker-only factory; importing PyAV is deferred until invocation."""
    if not isinstance(identity, DecoderGeneration):
        raise ValueError('decoder generation identity is required')
    if not callable(av_module_loader):
        raise TypeError('PyAV module loader must be callable')

    def create():
        return PyAvTimestampedDecoder(identity, av_module=av_module_loader('av'))

    return create


__all__ = ['PyAvTimestampedDecoder', 'pyav_decoder_factory']
