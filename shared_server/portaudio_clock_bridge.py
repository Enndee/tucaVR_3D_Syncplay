"""Explicit, fail-closed PortAudio stream-time to host-monotonic mapping.

PortAudio DAC timestamps and scheduled PCM deadlines use different clocks.
This module qualifies the mapping using a host-monotonic bracket around reads
of the opened stream's ``time`` property. It does not import sounddevice or
open a stream. The returned timestamp is a conservative lower bound, not proof
of acoustic presentation.
"""

from collections import deque
from dataclasses import dataclass
import math
import time

try:
    from .audio_timing import MAX_MONOTONIC_NS
    from .host_audio_clock import audio_host_clock_ns
except ImportError:
    from audio_timing import MAX_MONOTONIC_NS
    from host_audio_clock import audio_host_clock_ns


_NS_PER_SECOND = 1_000_000_000


@dataclass(frozen=True)
class PortAudioClockPolicy:
    """Explicit sampling and uncertainty limits for one PortAudio stream."""

    sample_window: int
    minimum_samples: int
    minimum_span_ns: int
    maximum_sample_age_ns: int
    maximum_uncertainty_ns: int
    maximum_relative_drift_ppb: int
    maximum_future_projection_ns: int

    def __post_init__(self):
        if (type(self.sample_window) is not int or
                not 2 <= self.sample_window <= 256 or
                type(self.minimum_samples) is not int or
                not 2 <= self.minimum_samples <= self.sample_window):
            raise ValueError('invalid PortAudio clock sample window')
        intervals = (
            self.minimum_span_ns,
            self.maximum_sample_age_ns,
            self.maximum_uncertainty_ns,
            self.maximum_relative_drift_ppb,
            self.maximum_future_projection_ns,
        )
        if any(type(value) is not int or not 0 <= value <= MAX_MONOTONIC_NS
               for value in intervals):
            raise ValueError('invalid PortAudio clock policy bound')
        if (self.minimum_span_ns <= 0 or
                self.maximum_sample_age_ns < self.minimum_span_ns):
            raise ValueError('PortAudio clock sample span must fit the freshness window')


@dataclass(frozen=True)
class PortAudioClockMapping:
    """Conservative server-monotonic estimate for one PortAudio DAC time."""

    monotonic_ns: int
    uncertainty_ns: int


@dataclass(frozen=True)
class PortAudioClockFailureEvidence:
    """Bounded numeric evidence for a fail-closed clock qualification error."""

    reason: str
    sample_count: int
    interval_ns: int
    gap_ns: int
    allowed_drift_ns: int
    maximum_relative_drift_ppb: int
    previous_bracket_width_ns: int
    current_bracket_width_ns: int


@dataclass(frozen=True)
class PortAudioDacProjectionFailureEvidence:
    """Bounded numeric evidence for a callback DAC time outside projection policy."""

    reason: str
    sample_count: int
    stream_dac_ns: int
    last_stream_ns: int
    projection_ns: int
    maximum_future_projection_ns: int
    maximum_sample_age_ns: int


class PortAudioMonotonicClockBridge:
    """Map one stream clock using host-time brackets around stream-time reads.

    For each sample the owner thread reads host monotonic time, reads
    ``stream.time``, then reads host monotonic time again. The true host time of
    the stream-clock observation lies inside that bracket. The callback uses
    the latest bracket's lower offset and subtracts a caller-bounded drift
    margin before mapping its future DAC timestamp. Callback reads consume an
    immutable snapshot; only the monitor thread calls ``observe``.
    """

    def __init__(self, policy):
        if not isinstance(policy, PortAudioClockPolicy):
            raise ValueError('explicit PortAudio clock policy required')
        self.policy = policy
        self._samples = deque()
        self._failure_reason = None
        self._failure_evidence = None
        self._first_failure_record = None
        self._snapshot = None
        self._trace = deque(maxlen=512)
        self._callback_count = 0
        self._ok_count = 0
        self._warming_count = 0
        self._overlap_count = 0
        self._rejected_count = 0
        self._max_bracket_width_ns = 0
        self._max_drift_residual_ns = 0
        self._last_bracket_width_ns = 0
        self._last_stream_current_time = None
        self._monitor_sample_count = 0

    @property
    def failure_reason(self):
        return self._failure_reason

    @property
    def failure_evidence(self):
        """Return fixed-field evidence without exposing raw clock samples."""
        return self._failure_evidence

    @property
    def sample_count(self):
        return len(self._samples)

    @property
    def qualified(self):
        return self.qualified_at(audio_host_clock_ns())

    def qualified_at(self, host_now_ns):
        evidence = self._snapshot
        if (evidence is None or self._failure_reason is not None or
                type(host_now_ns) is not int or
                not 0 <= host_now_ns <= MAX_MONOTONIC_NS):
            return False
        _, _, last_host_after, _, _, _ = evidence
        return (host_now_ns >= last_host_after and
                host_now_ns - last_host_after <= self.policy.maximum_sample_age_ns)

    @staticmethod
    def _seconds_to_ns(value):
        if type(value) not in (int, float):
            return None
        try:
            seconds = float(value)
            if not math.isfinite(seconds) or seconds < 0:
                return None
            scaled_ns = seconds * _NS_PER_SECOND
            if not math.isfinite(scaled_ns) or scaled_ns > MAX_MONOTONIC_NS:
                return None
            value_ns = round(scaled_ns)
            quantum_ns = max(1, math.ceil(math.ulp(seconds) * _NS_PER_SECOND))
        except (OverflowError, ValueError):
            return None
        if not 0 <= value_ns <= MAX_MONOTONIC_NS:
            return None
        return value_ns, quantum_ns

    def observe(self, stream_current_time, host_before_ns, host_after_ns):
        """Retain one bracketed sample; return True once policy qualifies it."""
        if self._failure_reason is not None:
            return False
        stream = self._seconds_to_ns(stream_current_time)
        if (stream is None or type(host_before_ns) is not int or
                type(host_after_ns) is not int or
                not 0 <= host_before_ns <= host_after_ns <= MAX_MONOTONIC_NS):
            self._failure_reason = 'invalid_portaudio_clock_sample'
            return False
        stream_ns, quantization_ns = stream
        lower_offset_ns = host_before_ns - stream_ns - quantization_ns
        upper_offset_ns = host_after_ns - stream_ns + quantization_ns
        if (abs(lower_offset_ns) > MAX_MONOTONIC_NS or
                abs(upper_offset_ns) > MAX_MONOTONIC_NS):
            self._failure_reason = 'portaudio_clock_offset_out_of_range'
            return False
        if self._samples:
            previous = self._samples[-1]
            if (stream_ns <= previous[0] or host_before_ns < previous[1] or
                    host_after_ns < previous[2]):
                self._failure_reason = 'portaudio_clock_regressed'
                return False
        self._samples.append((stream_ns, host_before_ns, host_after_ns,
                              lower_offset_ns, upper_offset_ns, quantization_ns))
        self._monitor_sample_count += 1
        self._last_stream_current_time = stream_ns
        bracket_width_ns = upper_offset_ns - lower_offset_ns
        self._last_bracket_width_ns = bracket_width_ns
        if bracket_width_ns > self._max_bracket_width_ns:
            self._max_bracket_width_ns = bracket_width_ns
        while len(self._samples) > self.policy.sample_window:
            self._samples.popleft()
        while (len(self._samples) > 1 and
               host_after_ns - self._samples[0][1] >
               self.policy.maximum_sample_age_ns):
            self._samples.popleft()
        self._snapshot = self._evaluate()
        return self._snapshot is not None

    def _evaluate(self):
        if (self._failure_reason is not None or
                len(self._samples) < self.policy.minimum_samples):
            return None
        first = self._samples[0]
        last = self._samples[-1]
        span_ns = last[0] - first[0]
        if (span_ns < self.policy.minimum_span_ns or
                last[2] - first[1] > self.policy.maximum_sample_age_ns):
            return None

        # Check that every pair of offset brackets can be explained by the
        # configured relative drift plus timestamp quantization.
        previous = first
        for sample in list(self._samples)[1:]:
            delta_ns = sample[0] - previous[0]
            gap_ns = max(sample[3] - previous[4],
                         previous[3] - sample[4], 0)
            allowed_drift_ns = (
                self.policy.maximum_relative_drift_ppb * delta_ns //
                _NS_PER_SECOND)
            if gap_ns > self._max_drift_residual_ns:
                self._max_drift_residual_ns = gap_ns
            if gap_ns > allowed_drift_ns:
                self._failure_reason = 'portaudio_clock_drift_limit'
                self._failure_evidence = PortAudioClockFailureEvidence(
                    reason=self._failure_reason,
                    sample_count=len(self._samples),
                    interval_ns=delta_ns,
                    gap_ns=gap_ns,
                    allowed_drift_ns=allowed_drift_ns,
                    maximum_relative_drift_ppb=(
                        self.policy.maximum_relative_drift_ppb),
                    previous_bracket_width_ns=previous[4] - previous[3],
                    current_bracket_width_ns=sample[4] - sample[3],
                )
                return None
            previous = sample

        bracket_width_ns = last[4] - last[3]
        if bracket_width_ns > self.policy.maximum_uncertainty_ns:
            self._failure_reason = 'portaudio_clock_uncertainty_limit'
            return None
        # Snapshot is immutable for callback-side reads.
        return (last[0], last[1], last[2], last[3], last[4],
                bracket_width_ns)

    def _record_trace(self, outcome, *, host_now_ns, last_host_after_ns=None,
                      sample_age_ns=None, callback_current_ns=None,
                      stream_dac_ns=None, last_stream_ns=None,
                      projection_ns=None, uncertainty_ns=None,
                      mapped_ns=None, reason=None):
        entry = (
            outcome, host_now_ns, last_host_after_ns, sample_age_ns,
            callback_current_ns, stream_dac_ns, last_stream_ns,
            projection_ns, uncertainty_ns, mapped_ns, reason,
        )
        self._trace.append(entry)
        if reason is not None and self._first_failure_record is None:
            self._first_failure_record = entry

    def trace_snapshot(self):
        """Return a copy of bounded callback timing tuples collected outside the callback."""
        items = list(self._trace)
        keys = (
            'outcome', 'host_now_ns', 'last_host_after_ns', 'sample_age_ns',
            'callback_current_ns', 'stream_dac_ns', 'last_stream_ns',
            'projection_ns', 'uncertainty_ns', 'mapped_ns', 'reason',
        )
        return [dict(zip(keys, item)) for item in items]

    def summary(self):
        """Return bounded aggregate timing statistics safe for diagnostics."""
        items = list(self._trace)
        projections = sorted(item[7] for item in items if item[7] is not None)
        ages = sorted(item[3] for item in items if item[3] is not None)
        uncertainties = sorted(item[8] for item in items if item[8] is not None)
        dac_leads = sorted(
            item[5] - item[4] for item in items
            if item[5] is not None and item[4] is not None
        )

        def _stats(values):
            if not values:
                return None
            n = len(values)
            return {
                'count': n,
                'min_ns': values[0],
                'p50_ns': values[n // 2],
                'p95_ns': values[min(n - 1, int(n * 0.95))],
                'max_ns': values[-1],
            }

        first_failure = None
        if self._first_failure_record is not None:
            keys = (
                'outcome', 'host_now_ns', 'last_host_after_ns', 'sample_age_ns',
                'callback_current_ns', 'stream_dac_ns', 'last_stream_ns',
                'projection_ns', 'uncertainty_ns', 'mapped_ns', 'reason',
            )
            first_failure = dict(zip(keys, self._first_failure_record))

        return {
            'monitor_sample_count': self._monitor_sample_count,
            'retained_sample_count': len(self._samples),
            'callback_count': self._callback_count,
            'ok_count': self._ok_count,
            'warming_count': self._warming_count,
            'overlap_count': self._overlap_count,
            'rejected_count': self._rejected_count,
            'last_bracket_width_ns': self._last_bracket_width_ns,
            'max_bracket_width_ns': self._max_bracket_width_ns,
            'max_drift_residual_ns': self._max_drift_residual_ns,
            'projection_stats': _stats(projections),
            'sample_age_stats': _stats(ages),
            'uncertainty_stats': _stats(uncertainties),
            'dac_lead_stats': _stats(dac_leads),
            'failure_reason': self._failure_reason,
            'first_failure': first_failure,
        }

    def map_dac_time(self, stream_dac_time, host_now_ns, *,
                     callback_current_time=None):
        """Return a conservative lower-bound host timestamp for one DAC time.

        ``None`` means clock qualification is still warming or the DAC time is
        outside projection/uncertainty policy. A stale qualified sample latches
        a failure so an active output cannot silently keep using old evidence.
        """
        self._callback_count += 1
        current_parsed = (
            self._seconds_to_ns(callback_current_time)
            if callback_current_time is not None else None
        )
        callback_current_ns = current_parsed[0] if current_parsed is not None else None

        stream = self._seconds_to_ns(stream_dac_time)
        evidence = self._snapshot
        if stream is None or type(host_now_ns) is not int or not 0 <= host_now_ns <= MAX_MONOTONIC_NS:
            self._failure_reason = 'invalid_portaudio_dac_time'
            self._rejected_count += 1
            self._record_trace(
                'invalid', host_now_ns=host_now_ns if type(host_now_ns) is int else None,
                callback_current_ns=callback_current_ns,
                reason=self._failure_reason)
            return None
        dac_ns, dac_quantization_ns = stream
        if evidence is None or self._failure_reason is not None:
            self._warming_count += 1
            self._record_trace(
                'warming', host_now_ns=host_now_ns,
                callback_current_ns=callback_current_ns,
                stream_dac_ns=dac_ns,
                reason=self._failure_reason)
            return None
        last_stream_ns, _, last_host_after, lower_offset_ns, _, bracket_width_ns = evidence
        # A callback can overlap the monitor's host-time bracket. Its entry
        # timestamp predates the just-published sample, so use silence for that
        # callback and let the next callback consume the completed evidence.
        if host_now_ns < last_host_after:
            self._overlap_count += 1
            self._record_trace(
                'overlap', host_now_ns=host_now_ns,
                last_host_after_ns=last_host_after,
                sample_age_ns=host_now_ns - last_host_after,
                callback_current_ns=callback_current_ns,
                stream_dac_ns=dac_ns,
                last_stream_ns=last_stream_ns,
                projection_ns=dac_ns - last_stream_ns)
            return None
        sample_age_ns = host_now_ns - last_host_after
        if sample_age_ns > self.policy.maximum_sample_age_ns:
            self._failure_reason = 'portaudio_clock_sample_stale'
            self._rejected_count += 1
            self._record_trace(
                'stale', host_now_ns=host_now_ns,
                last_host_after_ns=last_host_after,
                sample_age_ns=sample_age_ns,
                callback_current_ns=callback_current_ns,
                stream_dac_ns=dac_ns,
                last_stream_ns=last_stream_ns,
                projection_ns=dac_ns - last_stream_ns,
                reason=self._failure_reason)
            return None
        projection_ns = dac_ns - last_stream_ns
        if (projection_ns > self.policy.maximum_future_projection_ns or
                projection_ns < -self.policy.maximum_sample_age_ns):
            self._failure_reason = 'portaudio_dac_projection_limit'
            self._rejected_count += 1
            self._failure_evidence = PortAudioDacProjectionFailureEvidence(
                reason=self._failure_reason,
                sample_count=len(self._samples),
                stream_dac_ns=dac_ns,
                last_stream_ns=last_stream_ns,
                projection_ns=projection_ns,
                maximum_future_projection_ns=(
                    self.policy.maximum_future_projection_ns),
                maximum_sample_age_ns=self.policy.maximum_sample_age_ns,
            )
            self._record_trace(
                'projection_limit', host_now_ns=host_now_ns,
                last_host_after_ns=last_host_after,
                sample_age_ns=sample_age_ns,
                callback_current_ns=callback_current_ns,
                stream_dac_ns=dac_ns,
                last_stream_ns=last_stream_ns,
                projection_ns=projection_ns,
                reason=self._failure_reason)
            return None
        drift_horizon_ns = abs(projection_ns)
        drift_margin_ns = (
            self.policy.maximum_relative_drift_ppb * drift_horizon_ns //
            _NS_PER_SECOND)
        uncertainty_ns = (bracket_width_ns + 2 * drift_margin_ns +
                          2 * dac_quantization_ns)
        if uncertainty_ns > self.policy.maximum_uncertainty_ns:
            self._failure_reason = 'portaudio_clock_uncertainty_limit'
            self._rejected_count += 1
            self._record_trace(
                'uncertainty_limit', host_now_ns=host_now_ns,
                last_host_after_ns=last_host_after,
                sample_age_ns=sample_age_ns,
                callback_current_ns=callback_current_ns,
                stream_dac_ns=dac_ns,
                last_stream_ns=last_stream_ns,
                projection_ns=projection_ns,
                uncertainty_ns=uncertainty_ns,
                reason=self._failure_reason)
            return None
        mapped_ns = (dac_ns + lower_offset_ns - drift_margin_ns -
                     dac_quantization_ns)
        if not 0 <= mapped_ns <= MAX_MONOTONIC_NS:
            self._failure_reason = 'portaudio_clock_mapping_out_of_range'
            self._rejected_count += 1
            self._record_trace(
                'range', host_now_ns=host_now_ns,
                last_host_after_ns=last_host_after,
                sample_age_ns=sample_age_ns,
                callback_current_ns=callback_current_ns,
                stream_dac_ns=dac_ns,
                last_stream_ns=last_stream_ns,
                projection_ns=projection_ns,
                uncertainty_ns=uncertainty_ns,
                reason=self._failure_reason)
            return None
        self._ok_count += 1
        self._record_trace(
            'ok', host_now_ns=host_now_ns,
            last_host_after_ns=last_host_after,
            sample_age_ns=sample_age_ns,
            callback_current_ns=callback_current_ns,
            stream_dac_ns=dac_ns,
            last_stream_ns=last_stream_ns,
            projection_ns=projection_ns,
            uncertainty_ns=uncertainty_ns,
            mapped_ns=mapped_ns)
        return PortAudioClockMapping(mapped_ns, uncertainty_ns)


__all__ = [
    'PortAudioClockFailureEvidence',
    'PortAudioClockMapping',
    'PortAudioClockPolicy',
    'PortAudioDacProjectionFailureEvidence',
    'PortAudioMonotonicClockBridge',
]
