"""Explicit WASAPI owner for the scheduled PCM callback core.

Constructing this object opens nothing. ``start()`` must be called explicitly
with one selected PortAudio device index whose stable Windows endpoint ID is
known. The callback remains silent until the clock bridge qualifies and the
exact route guard allows output. Device identity monitoring and stream teardown
run on owner threads, never from the PortAudio callback.

The GUI can construct this opt-in adapter from an explicit policy file, stable
endpoint ID and device index. It still opens only when playback starts. A
successful PortAudio drain is not acoustic proof and does not qualify channel
routing.
"""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
import ctypes
import logging
import math
import sys
import threading
import time

try:
    from .portaudio_clock_bridge import PortAudioMonotonicClockBridge
    from .host_audio_clock import audio_host_clock_ns
    from .scheduled_pcm_output import (
        BYTES_PER_FRAME,
        CHANNELS,
        SAMPLE_RATE,
        ScheduledPcmOutputBuffer,
        ScheduledPcmOutputStatus,
    )
    from .windows_endpoint import (
        portaudio_endpoint_id,
        portaudio_index_for_endpoint_id,
    )
except ImportError:
    from portaudio_clock_bridge import PortAudioMonotonicClockBridge
    from host_audio_clock import audio_host_clock_ns
    from scheduled_pcm_output import (
        BYTES_PER_FRAME,
        CHANNELS,
        SAMPLE_RATE,
        ScheduledPcmOutputBuffer,
        ScheduledPcmOutputStatus,
    )
    from windows_endpoint import (
        portaudio_endpoint_id,
        portaudio_index_for_endpoint_id,
    )


_LOGGER = logging.getLogger(__name__)


@contextmanager
def _windows_com_mta():
    """Ensure the calling Windows thread has a COM apartment during WASAPI open/start.

    ``windows_endpoint.portaudio_endpoint_id()`` initializes and uninitializes COM
    per call, leaving background worker threads (such as ``ticketed-pcm-owner``)
    without an apartment when PortAudio starts the WASAPI stream.
    """
    if sys.platform != 'win32':
        yield
        return
    ole = ctypes.WinDLL('ole32')
    ole.CoInitializeEx.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    ole.CoInitializeEx.restype = ctypes.c_int32
    ole.CoUninitialize.argtypes = ()
    ole.CoUninitialize.restype = None
    initialized = ole.CoInitializeEx(None, 0)
    # 0x80010106 == RPC_E_CHANGED_MODE: reuse the thread's existing apartment.
    if initialized < 0 and (initialized & 0xffffffff) != 0x80010106:
        raise OSError(f'COM initialization failed (0x{initialized & 0xffffffff:08x})')
    try:
        yield
    finally:
        if initialized >= 0:
            ole.CoUninitialize()


def _time_field(time_info, name):
    if isinstance(time_info, dict):
        return time_info.get(name)
    return getattr(time_info, name, None)


@dataclass(frozen=True)
class PortAudioScheduledOutputStatus:
    """Diagnostic state separating callback handoff from backend drain."""

    generation_identity: object | None
    pcm: ScheduledPcmOutputStatus
    stream_started: bool
    backend_drain_completed: bool
    clock_ready: bool
    closed: bool
    failure_reason: str | None


class PortAudioScheduledOutput:
    """Own one explicit six-channel WASAPI stream and scheduled PCM buffer."""

    def __init__(self, *, endpoint_id, device_index, pcm_buffer,
                 clock_bridge, endpoint_check_interval_seconds,
                 blocksize_frames,
                 generation_identity=None,
                 sounddevice_module=None, endpoint_identity=portaudio_endpoint_id,
                 endpoint_index_resolver=portaudio_index_for_endpoint_id,
                 monotonic_ns=audio_host_clock_ns, on_failure=None):
        if not isinstance(endpoint_id, str) or not endpoint_id.strip():
            raise ValueError('explicit stable Windows endpoint ID required')
        if type(device_index) is not int or device_index < 0:
            raise ValueError('explicit nonnegative WASAPI device index required')
        if not isinstance(pcm_buffer, ScheduledPcmOutputBuffer):
            raise ValueError('scheduled PCM output buffer required')
        if not isinstance(clock_bridge, PortAudioMonotonicClockBridge):
            raise ValueError('explicit PortAudio clock bridge required')
        if type(blocksize_frames) is not int or not 1 <= blocksize_frames <= 8192:
            raise ValueError('explicit callback block size must be 1..8192 frames')
        if not callable(endpoint_identity):
            raise ValueError('endpoint identity provider required')
        if not callable(endpoint_index_resolver):
            raise ValueError('endpoint index resolver required')
        if (type(endpoint_check_interval_seconds) not in (int, float) or
                not math.isfinite(endpoint_check_interval_seconds) or
                not 0.01 <= endpoint_check_interval_seconds <= 0.1):
            raise ValueError('explicit endpoint check interval must be 10..100 ms')
        if (endpoint_check_interval_seconds * 1_000_000_000 >=
                clock_bridge.policy.maximum_sample_age_ns):
            raise ValueError('endpoint monitor interval must be shorter than clock sample age')
        if not callable(monotonic_ns):
            raise ValueError('monotonic clock provider required')
        if on_failure is not None and not callable(on_failure):
            raise ValueError('output failure callback must be callable')
        self.endpoint_id = endpoint_id
        self.device_index = device_index
        self.pcm_buffer = pcm_buffer
        self.clock_bridge = clock_bridge
        self.endpoint_check_interval_seconds = float(endpoint_check_interval_seconds)
        self.blocksize_frames = blocksize_frames
        self.generation_identity = generation_identity
        self._silence_bytes = bytes(blocksize_frames * BYTES_PER_FRAME)
        self.sd = sounddevice_module
        self.endpoint_identity = endpoint_identity
        self.endpoint_index_resolver = endpoint_index_resolver
        self.active_device_index = None
        self.monotonic_ns = monotonic_ns
        self.on_failure = on_failure
        self.stream = None
        self.failure_reason = None
        self._callback_fault = False
        self._callback_stop_requested = False
        self._render_guard = None
        self._start_claimed = False
        self._stream_started = False
        self._closed = False
        self._lifecycle_lock = threading.Lock()
        self._failure_notify_lock = threading.Lock()
        self._failure_notified = False
        self._stream_finished = threading.Event()
        self._monitor_stop = threading.Event()
        self._monitor_thread = None

    @property
    def clock_ready(self):
        return (self.healthy and
                self.clock_bridge.qualified_at(self.monotonic_ns()))

    @property
    def start_requested(self):
        return self._start_claimed

    @property
    def healthy(self):
        return (not self._closed and not self._callback_fault and self.failure_reason is None and
                not self.pcm_buffer.failed and not self.pcm_buffer.cancelled)

    def status_snapshot(self):
        """Capture owner-thread output state without implying acoustic drain."""
        return PortAudioScheduledOutputStatus(
            generation_identity=(self.generation_identity
                                 if self.generation_identity is not None
                                 else self.pcm_buffer.identity),
            pcm=self.pcm_buffer.status_snapshot(),
            stream_started=self._stream_started,
            backend_drain_completed=(self._callback_stop_requested and
                                     self._stream_finished.is_set()),
            clock_ready=self.clock_ready,
            closed=self._closed,
            failure_reason=self.failure_reason or self.pcm_buffer.failure_reason)

    def submit(self, block, can_submit):
        """Ticket-owner callback with the interface expected by its worker."""
        if (not self.healthy or self._closed or self.stream is None or
                not self._stream_started):
            _LOGGER.warning(
                'PortAudio output submit rejected: healthy=%s closed=%s stream=%s started=%s failure=%r buf_failure=%r',
                self.healthy, self._closed, self.stream is not None,
                self._stream_started, self.failure_reason,
                self.pcm_buffer.failure_reason)
            return False
        accepted = self.pcm_buffer.submit(block, can_submit)
        if accepted:
            # This exact admission guard remains the final output fence. The
            # output buffer rechecks it immediately before and after copying.
            self._render_guard = can_submit
        return accepted

    def _can_render_current(self):
        if not self.healthy:
            return False
        guard = self._render_guard
        return guard is not None and guard() and self.healthy

    def _latch_failure(self, reason):
        if self.failure_reason is None:
            self.failure_reason = reason
        self._callback_fault = True

    def _notify_failure(self):
        callback = self.on_failure
        reason = self.failure_reason
        if callback is None or reason is None or reason == 'scheduled_output_cancelled':
            return
        with self._failure_notify_lock:
            if self._failure_notified:
                return
            self._failure_notified = True
        try:
            threading.Thread(
                target=callback, args=(reason,),
                name='scheduled-portaudio-failure-notify', daemon=True).start()
        except Exception:
            self._latch_failure('portaudio_failure_notification_failed')
            try:
                callback('portaudio_failure_notification_failed')
            except Exception:
                pass

    def _validate_endpoint(self, sd):
        device_index = self.endpoint_index_resolver(sd, self.endpoint_id)
        if type(device_index) is not int or device_index < 0:
            raise ValueError('stable Windows endpoint did not resolve to a valid PortAudio index')
        device = sd.query_devices(device_index)
        host_api = sd.query_hostapis(device['hostapi'])
        if (host_api.get('name') != 'Windows WASAPI' or
                device.get('max_output_channels', 0) < CHANNELS):
            raise ValueError('selected device is not six-channel Windows WASAPI output')
        if self.endpoint_identity(sd, device_index) != self.endpoint_id:
            raise ValueError('selected PortAudio device does not match endpoint ID')
        wasapi_settings = getattr(sd, 'WasapiSettings', None)
        if not callable(wasapi_settings):
            raise ValueError('PortAudio WASAPI settings unavailable')
        extra_settings = wasapi_settings(exclusive=False, auto_convert=True)
        settings = dict(device=device_index, samplerate=SAMPLE_RATE,
                        channels=CHANNELS, dtype='float32',
                        blocksize=self.blocksize_frames,
                        extra_settings=extra_settings)
        sd.check_output_settings(
            device=device_index, samplerate=SAMPLE_RATE,
            channels=CHANNELS, dtype='float32', extra_settings=extra_settings)
        if self.endpoint_identity(sd, device_index) != self.endpoint_id:
            raise ValueError('Windows endpoint changed during output qualification')
        self.active_device_index = device_index
        return settings

    def start(self):
        """Open and start the explicitly selected stream; never called implicitly."""
        with self._lifecycle_lock:
            if self._closed or self._start_claimed or self.stream is not None:
                raise RuntimeError('scheduled PortAudio output cannot be restarted')
            self._start_claimed = True
        try:
            with _windows_com_mta():
                if self.sd is None:
                    import sounddevice as sd
                    self.sd = sd
                settings = self._validate_endpoint(self.sd)
                stream = self.sd.RawOutputStream(
                    **settings,
                    callback=self._callback,
                    finished_callback=self._finished_callback)
                if self.endpoint_identity(self.sd, self.active_device_index) != self.endpoint_id:
                    stream.close(ignore_errors=False)
                    raise RuntimeError('Windows endpoint changed before stream start')
                with self._lifecycle_lock:
                    if self._closed:
                        stream.close(ignore_errors=False)
                        raise RuntimeError('scheduled PortAudio output was closed')
                    self.stream = stream
                    self._stream_started = True
                    stream.start()
                    monitor = threading.Thread(
                        target=self._watch_endpoint,
                        name='scheduled-portaudio-endpoint-watch', daemon=True)
                    self._monitor_thread = monitor
                    monitor.start()
            return self
        except Exception as exc:
            _LOGGER.warning(
                'PortAudio stream start failed: type=%s detail=%s device_index=%r active_index=%r',
                type(exc).__name__, str(exc), self.device_index, self.active_device_index)
            self._latch_failure('scheduled_portaudio_start_failed')
            self.close()
            raise

    def wait_clock_ready(self, timeout_seconds, cancel=None):
        """Wait outside the audio callback for fresh clock evidence."""
        if (type(timeout_seconds) not in (int, float) or
                not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError('positive clock qualification timeout required')
        if self.stream is None or not self._stream_started:
            raise RuntimeError('scheduled PortAudio output is not active')
        deadline = time.monotonic() + timeout_seconds
        while True:
            if self.failure_reason is not None or self._callback_fault:
                self.close()
                return False
            if self.clock_bridge.failure_reason is not None:
                self._latch_failure(self.clock_bridge.failure_reason)
                self.close()
                return False
            if self.clock_ready:
                return True
            if cancel is not None and cancel.is_set():
                self.cancel()
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._latch_failure('portaudio_clock_qualification_timeout')
                self.close()
                return False
            self._monitor_stop.wait(min(0.01, remaining))

    def _silence(self, outdata):
        fill = getattr(outdata, 'fill', None)
        if callable(fill):
            fill(0)
        elif len(outdata) == len(self._silence_bytes):
            outdata[:] = self._silence_bytes
        else:
            outdata[:] = bytes(len(outdata))

    def _raise_callback_stop(self, exception_name):
        exception_type = getattr(self.sd, exception_name, None)
        if exception_type is None:
            self._latch_failure('portaudio_callback_control_exception_unavailable')
            raise RuntimeError('PortAudio callback control exception unavailable')
        raise exception_type

    def _callback(self, outdata, frames, time_info, status):
        try:
            if self._callback_fault or self.failure_reason is not None:
                self._silence(outdata)
                self._raise_callback_stop('CallbackAbort')
            if status and getattr(status, 'output_underflow', False):
                self._latch_failure('portaudio_output_underflow')
                self._silence(outdata)
                self._raise_callback_stop('CallbackAbort')

            if type(frames) is not int or frames != self.blocksize_frames:
                self._latch_failure('portaudio_callback_blocksize_changed')
                self._silence(outdata)
                self._raise_callback_stop('CallbackAbort')

            dac_time = _time_field(time_info, 'outputBufferDacTime')
            current_time = _time_field(time_info, 'currentTime')
            mapping = self.clock_bridge.map_dac_time(
                dac_time, self.monotonic_ns(),
                callback_current_time=current_time)
            if mapping is None:
                if self.clock_bridge.failure_reason is not None:
                    self._latch_failure(self.clock_bridge.failure_reason)
                    self._silence(outdata)
                    self._raise_callback_stop('CallbackAbort')
                # The monitor is still gathering or refreshing clock evidence.
                self._silence(outdata)
                return

            result = self.pcm_buffer.render(
                outdata, frames, mapping.monotonic_ns,
                self._can_render_current,
                silence_buffer=self._silence_bytes)
            if result == 'fault':
                self._latch_failure(self.pcm_buffer.failure_reason or
                                    'scheduled_pcm_callback_fault')
                self._raise_callback_stop('CallbackAbort')
            if result == 'cancelled':
                self._raise_callback_stop('CallbackAbort')
            if result == 'drained':
                self._callback_stop_requested = True
                self._raise_callback_stop('CallbackStop')
        except Exception as exc:
            expected = (getattr(self.sd, 'CallbackAbort', None),
                        getattr(self.sd, 'CallbackStop', None))
            if expected and isinstance(exc, expected):
                raise
            self._latch_failure('scheduled_portaudio_callback_failed')
            try:
                self._silence(outdata)
            except Exception:
                pass
            abort = getattr(self.sd, 'CallbackAbort', None)
            if abort is not None:
                raise abort
            raise

    def _finished_callback(self):
        if self._callback_stop_requested:
            self._stream_finished.set()
        elif not self._closed and self.failure_reason is None:
            self._latch_failure('portaudio_stream_finished_unexpectedly')

    def _log_clock_failure_evidence(self, reason):
        evidence = self.clock_bridge.failure_evidence
        if evidence is None or evidence.reason != reason:
            return
        if hasattr(evidence, 'projection_ns'):
            direction = 'future' if evidence.projection_ns > 0 else 'past'
            _LOGGER.warning(
                'PortAudio DAC projection rejected: '
                'reason=%s direction=%s sample_count=%d stream_dac_ns=%d last_stream_ns=%d '
                'projection_ns=%d maximum_future_projection_ns=%d '
                'maximum_sample_age_ns=%d',
                evidence.reason,
                direction,
                evidence.sample_count,
                evidence.stream_dac_ns,
                evidence.last_stream_ns,
                evidence.projection_ns,
                evidence.maximum_future_projection_ns,
                evidence.maximum_sample_age_ns)
            return
        _LOGGER.warning(
            'PortAudio clock qualification rejected: '
            'reason=%s sample_count=%d interval_ns=%d gap_ns=%d '
            'allowed_drift_ns=%d maximum_relative_drift_ppb=%d '
            'previous_bracket_width_ns=%d current_bracket_width_ns=%d',
            evidence.reason,
            evidence.sample_count,
            evidence.interval_ns,
            evidence.gap_ns,
            evidence.allowed_drift_ns,
            evidence.maximum_relative_drift_ppb,
            evidence.previous_bracket_width_ns,
            evidence.current_bracket_width_ns)

    def _watch_endpoint(self):
        while not self._monitor_stop.wait(self.endpoint_check_interval_seconds):
            if self._closed or self._stream_finished.is_set():
                return
            if self._callback_fault or self.failure_reason is not None:
                if self.failure_reason == 'device_clock_regressed' or self.pcm_buffer.failure_reason == 'device_clock_regressed':
                    try:
                        _LOGGER.warning(
                            'device_clock_regressed clock trace tail=%r',
                            self.clock_bridge.trace_snapshot()[-6:])
                    except Exception:
                        pass
                self._log_clock_failure_evidence(
                    self.clock_bridge.failure_reason)
                try:
                    self.close()
                except Exception:
                    pass
                return
            try:
                try:
                    current_endpoint_id = self.endpoint_identity(
                        self.sd, self.active_device_index)
                except Exception:
                    current_endpoint_id = None
                if current_endpoint_id != self.endpoint_id:
                    # PortAudio indices can shift when devices are added or
                    # removed. Resolve the same stable endpoint before treating
                    # an index change as loss of the selected output.
                    self.active_device_index = self.endpoint_index_resolver(
                        self.sd, self.endpoint_id)
                stream = self.stream
                if stream is None:
                    return
                host_before_ns = self.monotonic_ns()
                stream_time = stream.time
                host_after_ns = self.monotonic_ns()
                self.clock_bridge.observe(
                    stream_time, host_before_ns, host_after_ns)
                if self.clock_bridge.failure_reason is not None:
                    raise RuntimeError(self.clock_bridge.failure_reason)
            except Exception as exc:
                reason = (self.clock_bridge.failure_reason or
                          ('windows_endpoint_identity_changed'
                           if 'configured Windows endpoint' in str(exc) or
                           'endpoint index resolver' in str(exc)
                           else 'windows_endpoint_or_clock_monitor_failed'))
                self._log_clock_failure_evidence(reason)
                self._latch_failure(reason)
                try:
                    self.close()
                except Exception:
                    pass
                return

    def drain(self, timeout_seconds, cancel=None):
        """Wait for CallbackStop and PortAudio's finished callback.

        This proves only that the backend completed its queued stream buffer;
        it does not prove acoustic silence or AVR speaker drain.
        """
        if (type(timeout_seconds) not in (int, float) or
                not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError('positive output drain timeout required')
        if self.stream is None or not self._stream_started:
            raise RuntimeError('scheduled PortAudio output is not active')
        if not self.pcm_buffer.begin_drain():
            raise RuntimeError('scheduled PCM buffer cannot enter drain')
        deadline = time.monotonic() + timeout_seconds
        while not self._stream_finished.is_set():
            if self.failure_reason is not None or self._callback_fault:
                self.close()
                raise RuntimeError(self.failure_reason or 'scheduled output failed')
            if cancel is not None and cancel.is_set():
                self.cancel()
                raise RuntimeError('scheduled output drain cancelled')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._latch_failure('scheduled_output_drain_timeout')
                self.close()
                raise TimeoutError('scheduled output did not drain')
            self._stream_finished.wait(min(0.05, remaining))
        if self.failure_reason is not None:
            self.close()
            raise RuntimeError(self.failure_reason)
        self.close()
        return True

    def drain_output(self, admission, cancel, timeout_seconds):
        """Use the route pipeline's drain callback shape for this generation."""
        identity = getattr(getattr(admission, 'session', None), 'identity', None)
        if identity is None or self.pcm_buffer.identity != identity:
            raise RuntimeError('scheduled output does not own this decoder generation')
        return self.drain(timeout_seconds, cancel)

    def cancel(self):
        """Revoke queued PCM and abort the explicit stream outside its callback."""
        self.pcm_buffer.cancel()
        self._latch_failure('scheduled_output_cancelled')
        self.close()
        return True

    def close(self):
        """Stop identity monitoring and abort/close the owned PortAudio stream."""
        self._monitor_stop.set()
        monitor = self._monitor_thread
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(1.0)
            if monitor.is_alive():
                self._latch_failure('endpoint_monitor_teardown_timeout')
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            stream, self.stream = self.stream, None
            started = self._stream_started
            self._stream_started = False
        if stream is None:
            self._notify_failure()
            return
        try:
            if started and not self._stream_finished.is_set():
                try:
                    stream.abort(ignore_errors=False)
                except Exception as exc:
                    # PortAudio returns -9983 ("Stream is stopped") when a
                    # CallbackAbort has already stopped the stream before
                    # owner-thread teardown calls abort().
                    if (self._callback_fault and
                            ('Stream is stopped' in str(exc) or '-9983' in str(exc))):
                        pass
                    else:
                        raise
            stream.close(ignore_errors=False)
        except Exception:
            self._latch_failure('scheduled_portaudio_teardown_failed')
            raise
        finally:
            self._notify_failure()


class PortAudioScheduledOutputFactory:
    """Create a fresh, single-use output stream for one PCM generation."""

    def __init__(self, *, endpoint_id, device_index, clock_policy,
                 endpoint_check_interval_seconds, blocksize_frames,
                 max_lateness_ns,
                 max_blocks, max_bytes, sounddevice_module=None,
                 endpoint_identity=portaudio_endpoint_id,
                 endpoint_index_resolver=portaudio_index_for_endpoint_id,
                 monotonic_ns=audio_host_clock_ns):
        self.endpoint_id = endpoint_id
        self.device_index = device_index
        self.clock_policy = clock_policy
        self.endpoint_check_interval_seconds = endpoint_check_interval_seconds
        self.blocksize_frames = blocksize_frames
        self.max_lateness_ns = max_lateness_ns
        self.max_blocks = max_blocks
        self.max_bytes = max_bytes
        self.sounddevice_module = sounddevice_module
        self.endpoint_identity = endpoint_identity
        self.endpoint_index_resolver = endpoint_index_resolver
        self.monotonic_ns = monotonic_ns
        self._lock = threading.Lock()
        self._active_identity = None
        self._active_output = None
        self._closed_statuses = deque(maxlen=32)
        # Reuse the output constructor for strict configuration validation
        # without importing sounddevice or opening an endpoint.
        PortAudioScheduledOutput(
            endpoint_id=endpoint_id, device_index=device_index,
            pcm_buffer=ScheduledPcmOutputBuffer(
                max_lateness_ns=max_lateness_ns,
                max_blocks=max_blocks, max_bytes=max_bytes),
            clock_bridge=PortAudioMonotonicClockBridge(clock_policy),
            endpoint_check_interval_seconds=endpoint_check_interval_seconds,
            blocksize_frames=blocksize_frames,
            sounddevice_module=sounddevice_module,
            endpoint_identity=endpoint_identity,
            endpoint_index_resolver=endpoint_index_resolver,
            monotonic_ns=monotonic_ns)

    @staticmethod
    def _admission_identity(admission):
        identity = getattr(getattr(admission, 'session', None), 'identity', None)
        if identity is None:
            raise ValueError('ticketed decoder admission identity required')
        return identity

    def _get(self, identity, *, route=None, admission=None, create=False):
        with self._lock:
            if self._active_output is not None:
                if self._active_identity != identity:
                    raise RuntimeError('previous scheduled output generation is not closed')
                return self._active_output
            if not create:
                return None
            if route is None or admission is None:
                raise ValueError('route and admission are required to create scheduled output')
            epoch = admission.ticket.binding.route_epoch
            output = PortAudioScheduledOutput(
                endpoint_id=self.endpoint_id,
                device_index=self.device_index,
                pcm_buffer=ScheduledPcmOutputBuffer(
                    max_lateness_ns=self.max_lateness_ns,
                    max_blocks=self.max_blocks,
                    max_bytes=self.max_bytes),
                clock_bridge=PortAudioMonotonicClockBridge(self.clock_policy),
                endpoint_check_interval_seconds=self.endpoint_check_interval_seconds,
                blocksize_frames=self.blocksize_frames,
                generation_identity=identity,
                sounddevice_module=self.sounddevice_module,
                endpoint_identity=self.endpoint_identity,
                endpoint_index_resolver=self.endpoint_index_resolver,
                monotonic_ns=self.monotonic_ns,
                on_failure=lambda reason: route._ticketed_pcm_failed(epoch, reason))
            self._active_identity = identity
            self._active_output = output
            return output

    def output_ready(self, route, admission, evidence):
        """Start this exact generation's stream and poll its clock readiness."""
        identity = self._admission_identity(admission)
        output = self._get(identity, route=route, admission=admission, create=True)
        if not output.start_requested:
            output.start()
        return output.clock_ready

    def submit(self, block, can_submit):
        output = self._get(block.identity)
        return output is not None and output.submit(block, can_submit)

    def drain_output(self, admission, cancel, timeout_seconds):
        identity = self._admission_identity(admission)
        output = self._get(identity)
        if output is None:
            raise RuntimeError('scheduled output generation is unavailable')
        return output.drain_output(admission, cancel, timeout_seconds)

    def close_output(self, admission):
        identity = self._admission_identity(admission)
        with self._lock:
            if self._active_output is None or self._active_identity != identity:
                return True
            output = self._active_output
        try:
            if output.status_snapshot().backend_drain_completed:
                # Preserve the successful drain record after normal playback.
                output.close()
            else:
                # Route teardown before backend completion revokes queued PCM;
                # closing the device alone would leave stale blocks retained.
                output.cancel()
        except Exception:
            status = output.status_snapshot()
            with self._lock:
                self._closed_statuses.append((identity, status))
            raise
        status = output.status_snapshot()
        with self._lock:
            self._closed_statuses.append((identity, status))
            if self._active_output is output and self._active_identity == identity:
                self._active_identity = None
                self._active_output = None
        return True

    def status_snapshot(self, identity=None):
        """Return live or recent exact-generation status for diagnostics."""
        with self._lock:
            output = self._active_output
            active_identity = self._active_identity
            if output is not None and (identity is None or identity == active_identity):
                pass
            else:
                for completed_identity, status in reversed(self._closed_statuses):
                    if identity is None or identity == completed_identity:
                        return status
                return None
        return output.status_snapshot()


def build_portaudio_ticketed_live_pcm_pipeline(output_factory, **pipeline_options):
    """Bind per-generation endpoint owners to the standard ticketed builder.

    The project lazy PyAV decoder factory and source-PTS-to-sample mapper are
    used when the caller does not override those two media callbacks. Callers
    still supply all clock/start policies, endpoint identity, queue capacities,
    timeouts and submit-ahead horizon. This helper binds fresh per-admission
    output, readiness, drain and cleanup callbacks and selects no timing policy.
    """
    if not isinstance(output_factory, PortAudioScheduledOutputFactory):
        raise ValueError('scheduled PortAudio output factory required')
    if any(key in pipeline_options for key in (
            'submit_block', 'drain_output', 'output_ready', 'close_output')):
        raise ValueError('PortAudio output callbacks are bound by this helper')
    try:
        from .live_session_quest_route import build_ticketed_live_pcm_pipeline
        from .pyav_timestamped_decoder import pyav_decoder_factory
        from .ticketed_media_timeline import make_live_start_sample_offset_provider
    except ImportError:
        from live_session_quest_route import build_ticketed_live_pcm_pipeline
        from pyav_timestamped_decoder import pyav_decoder_factory
        from ticketed_media_timeline import make_live_start_sample_offset_provider
    if 'decoder_factory_provider' not in pipeline_options:
        pipeline_options['decoder_factory_provider'] = pyav_decoder_factory
    if 'start_sample_offset_provider' not in pipeline_options:
        pipeline_options['start_sample_offset_provider'] = (
            make_live_start_sample_offset_provider(
                pipeline_options.get('presentation_lead_ns')))
    return build_ticketed_live_pcm_pipeline(
        submit_block=output_factory.submit,
        drain_output=output_factory.drain_output,
        output_ready=output_factory.output_ready,
        close_output=output_factory.close_output,
        **pipeline_options)


__all__ = [
    'PortAudioScheduledOutput',
    'PortAudioScheduledOutputStatus',
    'PortAudioScheduledOutputFactory',
    'build_portaudio_ticketed_live_pcm_pipeline',
]
