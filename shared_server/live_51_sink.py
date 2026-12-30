"""Explicit unscheduled AC-3 to WASAPI PCM experiment; not an audio clock.

No device or process is opened until start(). close() aborts, never drains.
"""
import collections
from dataclasses import dataclass
import math
import os
import queue
import shutil
import struct
import subprocess
import threading
import time

from output_51_test import RATE, registry_format
from quest_audio_receiver import MAX_RECORD, UNKNOWN_TS, validate_ac3
from tool_paths import find_tool

PCM_FRAME_BYTES = 24
CHUNK = 1536 * PCM_FRAME_BYTES
DEFAULT_ENCODED_QUEUE_BYTES = 1_048_576


@dataclass(frozen=True)
class PacketTiming:
    """Original source metadata retained with an encoded queue packet.

    This packet-level identity is intentionally not propagated onto decoded PCM:
    FFmpeg priming/delay and output framing do not provide a verified mapping here.
    """
    route_epoch: int
    generation: int
    pts: int
    dts: int
    time_base_num: int
    time_base_den: int
    packet_frame_count: int


def validate_packet_timing(route_epoch, generation, pts, dts, time_base_num, time_base_den):
    if (type(route_epoch) is not int or route_epoch <= 0 or
            type(generation) is not int or generation <= 0 or
            type(pts) is not int or pts == UNKNOWN_TS or type(dts) is not int or
            any(type(value) is not int or not 1 <= value <= 1_000_000_000
                for value in (time_base_num, time_base_den))):
        raise ValueError('invalid packet timing metadata')


class LiveAc3Sink:
    def __init__(self, endpoint, device_index, confirm_audible=False, *, sd=None,
                 ffmpeg=None, lookup=registry_format, encoded_capacity=16, pcm_capacity=16,
                 failure_event=None, encoded_byte_capacity=DEFAULT_ENCODED_QUEUE_BYTES,
                 route_cancel=None):
        if confirm_audible is not True:
            raise ValueError('explicit audible output confirmation required')
        if not isinstance(endpoint, str) or not endpoint or type(device_index) is not int or device_index < 0:
            raise ValueError('explicit endpoint and device index required')
        if (not 1 <= encoded_capacity <= 64 or not 1 <= pcm_capacity <= 64 or
                type(encoded_byte_capacity) is not int or not 1 <= encoded_byte_capacity <= 64 * MAX_RECORD):
            raise ValueError('invalid queue capacity')
        self.endpoint, self.device_index = endpoint, device_index
        self.sd, self.ffmpeg, self.lookup = sd, ffmpeg, lookup
        self.encoded = queue.Queue(encoded_capacity)
        self.encoded_byte_capacity = encoded_byte_capacity
        self.encoded_queued_bytes = 0
        self.encoded_lock = threading.Lock()
        self._timed_identity = None
        self.pcm = collections.deque()
        self.pcm_capacity = pcm_capacity
        self.lock = threading.Lock()
        self.failure_event = (threading.Event() if failure_event is None
                              else failure_event)
        self.route_cancel = route_cancel
        # Callback faults are latched without taking the PCM/lifecycle locks.
        # The receiver's existing watcher observes this monotonic flag and owns
        # route cancellation and sink teardown on its worker thread.
        self.callback_fault = False
        self.callback_fault_reason = None
        self.stopped = threading.Event()
        self.draining = threading.Event()
        self.feed_done = threading.Event()
        self.decoder_eof = threading.Event()
        self.callback_stop_requested = False
        self.stream_finished = threading.Event()
        self.drain_failed = threading.Event()
        self.error = None
        self.process = self.stream = None
        self.threads = []
        self.started = False
        self.closed = False
        self.drained = False
        self.close_lock = threading.Lock()
        self.lifecycle_lock = threading.Lock()
        self.close_requested = False

    def _fail(self, message):
        with self.lifecycle_lock:
            with self.lock:
                if self.error is None:
                    self.error = message
                    if self.failure_event is not None:
                        self.failure_event.set()
            self.stopped.set()
            self.drain_failed.set()

    def _latch_callback_fault(self, message):
        # This method is called only from the audio callback. Keep it to plain
        # one-way state publication; never acquire lifecycle/PCM locks here.
        if not self.callback_fault:
            self.callback_fault_reason = message
            self.callback_fault = True

    @staticmethod
    def _silence_callback_buffer(outdata):
        # sounddevice supplies a NumPy output view with an in-place fill method.
        # Keep a bytearray fallback for host fakes; it is not the device path.
        fill = getattr(outdata, 'fill', None)
        if fill is not None:
            fill(0)
        else:
            outdata[:] = bytes(len(outdata))

    def _check(self):
        self._check_route_cancel()
        if self.error:
            raise RuntimeError(self.error)
        if self.stopped.is_set():
            raise RuntimeError('audio sink stopped')

    def _check_route_cancel(self):
        if self._route_cancelled():
            raise RuntimeError('output route cancelled')

    def _route_cancelled(self):
        return self.route_cancel is not None and self.route_cancel.is_set()

    def start(self):
        if self.started or self.stopped.is_set():
            raise RuntimeError('audio sink cannot be restarted')
        self.started = True
        try:
            self._check_route_cancel()
            if self.sd is None:
                import sounddevice as sd
                self.sd = sd
            ffmpeg = self.ffmpeg or find_tool('ffmpeg')
            if not ffmpeg:
                raise RuntimeError('ffmpeg not found')
            name, _ = self.lookup(self.endpoint)
            device = self.sd.query_devices(self.device_index)
            host = self.sd.query_hostapis(device['hostapi'])
            matches = [d for d in self.sd.query_devices() if d['hostapi'] == device['hostapi']
                       and d['name'] == name and d['max_output_channels'] >= 6]
            if (host['name'] != 'Windows WASAPI' or device['name'] != name or
                    device['max_output_channels'] < 6 or len(matches) != 1):
                raise ValueError('selected WASAPI device does not uniquely match endpoint')
            self.sd.check_output_settings(device=self.device_index, channels=6, dtype='float32', samplerate=RATE)
            self._check_route_cancel()
            popen_kwargs = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=0)
            if os.name == 'nt':
                popen_kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
            self.process = subprocess.Popen([ffmpeg, '-nostdin', '-v', 'error', '-probesize', '32',
                '-analyzeduration', '0', '-f', 'ac3', '-i', 'pipe:0', '-f', 'f32le',
                '-acodec', 'pcm_f32le', '-flush_packets', '1', 'pipe:1'],
                **popen_kwargs)
            self._check_route_cancel()
            self.stream = self.sd.RawOutputStream(device=self.device_index, channels=6,
                dtype='float32', samplerate=RATE, callback=self._callback,
                finished_callback=self._stream_finished)
            self._check_route_cancel()
            for thread in [threading.Thread(target=self._feed, daemon=True),
                           threading.Thread(target=self._read, daemon=True)]:
                thread.start()
                self.threads.append(thread)
            self._check_route_cancel()
            self.stream.start()
            return self
        except Exception:
            self.close()
            raise

    def _write_packet(self, data, timing):
        if not self.started:
            raise RuntimeError('audio sink not started')
        self._check()
        if not isinstance(data, bytes) or not data or len(data) > MAX_RECORD:
            raise ValueError('invalid encoded packet size')
        frame_count = validate_ac3(data)
        if timing is None:
            packet_timing = None
        else:
            route_epoch, generation, pts, dts, num, den = timing
            validate_packet_timing(*timing)
            packet_timing = PacketTiming(
                route_epoch, generation, pts, dts, num, den, frame_count)
        with self.encoded_lock:
            # Recheck after acquiring the same lock used for byte reservation.
            # A writer may have passed the first check and waited here while
            # teardown began; it must not enqueue behind the shutdown drain.
            self._check()
            if self.draining.is_set():
                raise RuntimeError('audio sink draining')
            if packet_timing is not None:
                identity = (route_epoch, generation, num, den)
                if self._timed_identity is not None and identity != self._timed_identity:
                    raise ValueError('timed packet does not belong to this sink')
            if len(data) > self.encoded_byte_capacity - self.encoded_queued_bytes:
                overflow = True
            else:
                try:
                    self.encoded.put_nowait((data, packet_timing))
                    self.encoded_queued_bytes += len(data)
                    if packet_timing is not None:
                        self._timed_identity = identity
                    overflow = False
                except queue.Full:
                    overflow = True
        if overflow:
            self._fail('encoded audio queue overflow')
            raise RuntimeError('encoded audio queue overflow')
        self._check()

    def write(self, data):
        """Accept encoded bytes without source timing metadata (legacy path)."""
        self._write_packet(data, None)

    def write_packet(self, data, *, route_epoch, generation, pts, dts,
                     time_base_num, time_base_den):
        """Accept one timed identity per sink lifetime; no scheduling is implied."""
        self._write_packet(data, (route_epoch, generation, pts, dts,
                                  time_base_num, time_base_den))

    @staticmethod
    def _unpack_encoded(item):
        # Accept raw bytes for old injected test queues; normal admissions carry
        # one packet-level metadata value beside the exact encoded record.
        if (isinstance(item, tuple) and len(item) == 2 and
                isinstance(item[0], bytes) and
                (item[1] is None or isinstance(item[1], PacketTiming))):
            return item
        return item, None

    def _feed(self):
        try:
            while not self.stopped.is_set() and not self._route_cancelled():
                try:
                    item = self.encoded.get(timeout=.05)
                except queue.Empty:
                    # A writer may have enqueued after the timed get observed
                    # an empty queue but before drain froze new admissions.
                    with self.encoded_lock:
                        finish = (self.draining.is_set() and self.encoded.empty()
                                  and not self.stopped.is_set())
                    if finish and not self._route_cancelled():
                        self.process.stdin.close()
                        self.feed_done.set()
                        return
                    continue
                data, _packet_timing = self._unpack_encoded(item)
                # The worker owns a dequeued record; its bytes are no longer
                # part of the pending-queue budget while being written.
                with self.encoded_lock:
                    self.encoded_queued_bytes -= len(data)
                # Keep packet timing paired with this record through the write
                # into FFmpeg stdin, then discard it: this decoder invocation
                # does not establish a trustworthy packet-to-PCM mapping.
                view = memoryview(data)
                while view and not self.stopped.is_set() and not self._route_cancelled():
                    count = self.process.stdin.write(view)
                    if not count:
                        raise OSError('decoder pipe closed')
                    view = view[count:]
        except (OSError, ValueError) as exc:
            if not self.stopped.is_set() and not self._route_cancelled():
                self._fail('decoder input failed: ' + str(exc))
        finally:
            if self.stopped.is_set() or self.feed_done.is_set():
                self.feed_done.set()

    def _read(self):
        try:
            pending = bytearray()
            while not self.stopped.is_set() and not self._route_cancelled():
                data = self.process.stdout.read(CHUNK - len(pending))
                if self.stopped.is_set() or self._route_cancelled():
                    return
                if not data:
                    if self.draining.is_set() and not pending:
                        exit_code = self.process.wait(timeout=3)
                        if self.stopped.is_set() or self._route_cancelled():
                            return
                        if exit_code != 0:
                            self._fail('decoder exited unsuccessfully during drain')
                            return
                        self.decoder_eof.set()
                        return
                    raise OSError('decoder output closed')
                pending.extend(data)
                if len(pending) != CHUNK:
                    continue
                out = bytearray(CHUNK)
                for i, (value,) in enumerate(struct.iter_unpack('<f', pending)):
                    if not math.isfinite(value):
                        raise ValueError('non-finite decoded sample')
                    struct.pack_into('<f', out, i * 4, max(-.1, min(.1, value * .1)))
                with self.lock:
                    # Teardown sets stopped before acquiring this lock to clear
                    # PCM. A block prepared by the decoder before that point
                    # must not be admitted after shutdown cleanup.
                    if self.stopped.is_set() or self._route_cancelled():
                        return
                    if len(self.pcm) >= self.pcm_capacity:
                        raise ValueError('decoded audio queue overflow')
                    self.pcm.append(out)
                pending.clear()
        except (OSError, ValueError) as exc:
            if not self.stopped.is_set() and not self._route_cancelled():
                self._fail('decoder output failed: ' + str(exc))

    def _callback(self, outdata, frames, time_info, status):
        try:
            return self._callback_body(outdata, frames, time_info, status)
        except Exception as exc:
            callback_stop = getattr(self.sd, 'CallbackStop', None)
            if callback_stop is not None and isinstance(exc, callback_stop):
                raise
            self._latch_callback_fault('audio callback raised unexpectedly')
            try:
                self._silence_callback_buffer(outdata)
            except Exception:
                # paAbort is still required if even buffer initialization fails.
                pass
            # Preserve sounddevice's fail-stop/paAbort behavior. The prefilled
            # output remains silent where initialization succeeded, and the
            # receiver worker also gets a durable fault latch.
            raise

    def _callback_body(self, outdata, frames, time_info, status):
        # Always begin with silence. On the actual sounddevice path this is an
        # in-place NumPy fill, not a newly allocated silence bytes object.
        try:
            self._silence_callback_buffer(outdata)
        except Exception:
            self._latch_callback_fault('audio callback could not initialize output')
            # Do not return a potentially uninitialized buffer as paContinue.
            # Let sounddevice's configured paAbort error path stop the stream;
            # the receiver watcher still observes the latched fault.
            raise
        if (self.callback_fault or self.stopped.is_set() or
                (self.route_cancel is not None and self.route_cancel.is_set())):
            return
        # Underflow destroys continuity. Latch and let the receiver worker
        # cancel/close the route; never call _fail() from this callback.
        if status and getattr(status, 'output_underflow', False):
            self._latch_callback_fault('audio output underflow')
            return
        # A producer/teardown critical section must never make the audio
        # callback wait. Preserve the queue but permanently gate this sink so
        # those samples cannot resume as if they were still timely.
        try:
            acquired = self.lock.acquire(blocking=False)
        except Exception:
            self._latch_callback_fault('audio callback PCM lock failed')
            return
        if not acquired:
            self._latch_callback_fault('audio callback PCM contention')
            return
        callback_stop = False
        try:
            if (self.callback_fault or self.stopped.is_set() or
                    (self.route_cancel is not None and self.route_cancel.is_set())):
                return
            offset = 0
            while self.pcm and offset < len(outdata):
                block = self.pcm[0]
                n = min(len(block), len(outdata) - offset)
                outdata[offset:offset+n] = block[:n]
                offset += n
                if n == len(block):
                    self.pcm.popleft()
                else:
                    self.pcm[0] = block[n:]
            if self.route_cancel is not None and self.route_cancel.is_set():
                self._silence_callback_buffer(outdata)
                return
            callback_stop = (self.draining.is_set() and self.decoder_eof.is_set() and
                             not self.pcm)
            if callback_stop:
                self.callback_stop_requested = True
        except Exception:
            # Let the outer callback boundary latch, silence the entire output,
            # and propagate for sounddevice's configured paAbort result.
            raise
        finally:
            self.lock.release()
        if callback_stop:
            # sounddevice/PortAudio guarantees pending buffers are played after
            # CallbackStop; the finished callback is our completion signal.
            raise self.sd.CallbackStop

    def _stream_finished(self):
        if self._route_cancelled():
            return
        clean_stop_requested = self.callback_stop_requested
        if clean_stop_requested:
            self.stream_finished.set()
        elif not self.stopped.is_set():
            self._latch_callback_fault('audio stream finished without clean stop')

    def drain_with_cancel(self, cancel):
        """Allow the receiver to cancel without taking sink teardown ownership."""
        return self.drain(cancel=cancel)

    def drain(self, timeout=5.0, *, cancel=None):
        """Gracefully drain accepted AC-3 through PortAudio; not acoustic proof."""
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('invalid drain timeout')
        already_failed = False
        with self.lifecycle_lock:
            if self._route_cancelled() or (cancel is not None and cancel.is_set()):
                raise RuntimeError('audio drain cancelled')
            if (not self.started or self.close_requested or self.closed or
                    self.stream is None or self.process is None):
                raise RuntimeError('audio sink is not active')
            with self.encoded_lock:
                already_failed = (self.stopped.is_set() or self.error is not None or
                                  self.close_requested)
                if not already_failed and self.draining.is_set():
                    raise RuntimeError('audio sink drain already started')
                if not already_failed:
                    self.draining.set()
        if already_failed:
            self.close()
            raise RuntimeError('audio drain failed')

        deadline = time.monotonic() + timeout
        for event in (self.feed_done, self.decoder_eof, self.stream_finished):
            while not event.is_set():
                if self._route_cancelled() or (cancel is not None and cancel.is_set()):
                    raise RuntimeError('audio drain cancelled')
                if self.callback_fault:
                    self._fail(self.callback_fault_reason or 'audio callback failed')
                if self.drain_failed.is_set() or self.error:
                    failure = self.error or 'audio drain failed'
                    self.close()
                    raise RuntimeError(failure)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._fail('audio drain timeout')
                    self.close()
                    raise RuntimeError('audio drain timeout')
                event.wait(min(0.05, remaining))
            if self.callback_fault:
                self._fail(self.callback_fault_reason or 'audio callback failed')
            if self.drain_failed.is_set() or self.error:
                failure = self.error or 'audio drain failed'
                self.close()
                raise RuntimeError(failure)
        with self.lifecycle_lock:
            if self._route_cancelled() or (cancel is not None and cancel.is_set()):
                raise RuntimeError('audio drain cancelled')
            if (self.close_requested or self.drain_failed.is_set() or self.error or
                    self.stopped.is_set() or self.stream is None):
                drained = False
            else:
                self.drained = True
                drained = True
        if not drained:
            self.close()
            raise RuntimeError('audio drain failed')
        return True

    def close(self):
        # Publish abort intent before waiting for teardown ownership, so an
        # in-flight drain wakes immediately and cannot later claim success.
        with self.lifecycle_lock:
            self.close_requested = True
            if self.draining.is_set() and not self.drained:
                self.drain_failed.set()
        with self.close_lock:
            if self.closed:
                return
            self._close()
            with self.lifecycle_lock:
                self.closed = True

    def _close(self):
        self.stopped.set()
        errors = []
        if self.stream is not None:
            if not self.drained:
                try:
                    self.stream.abort()
                except Exception as exc:
                    errors.append(str(exc))
            try:
                self.stream.close()
            except Exception as exc:
                errors.append(str(exc))
        if self.process is not None:
            try:
                if self.process.poll() is None:
                    self.process.kill()
                self.process.wait(timeout=3)
            except Exception as exc:
                errors.append(str(exc))
        for thread in self.threads:
            thread.join(timeout=3)
            if thread.is_alive():
                errors.append('decoder worker did not stop')
        if self.process is not None:
            for pipe in (self.process.stdin, self.process.stdout):
                if pipe:
                    try:
                        pipe.close()
                    except Exception as exc:
                        errors.append(str(exc))
        with self.lock:
            self.pcm.clear()
        # Serialize queue cleanup with writers. Once stopped is set, writers
        # recheck under this lock and cannot append after this drain completes.
        with self.encoded_lock:
            while True:
                try:
                    self.encoded.get_nowait()
                except queue.Empty:
                    break
            self.encoded_queued_bytes = 0
        if errors:
            raise RuntimeError('audio teardown failed: ' + '; '.join(errors))