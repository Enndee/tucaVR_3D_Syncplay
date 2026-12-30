"""Opt-in Windows audio helper; not wired to State or the GUI."""
import ctypes as C
from ctypes import wintypes as W
import multiprocessing as mp
import sys
import time

from pcm_stream import PCMStreamError, PCMTeardownError
from pcm_preview import RATE


class _BasicLimit(C.Structure):
    _fields_ = [('process_time', C.c_int64), ('job_time', C.c_int64), ('flags', W.DWORD),
                ('min_ws', C.c_size_t), ('max_ws', C.c_size_t), ('active_limit', W.DWORD),
                ('affinity', C.c_size_t), ('priority', W.DWORD), ('scheduling', W.DWORD)]


class _ExtendedLimit(C.Structure):
    _fields_ = [('basic', _BasicLimit), ('io', C.c_uint64 * 6), ('memory', C.c_size_t * 4)]


class _Accounting(C.Structure):
    _fields_ = [('times', C.c_int64 * 4), ('faults', W.DWORD), ('total', W.DWORD),
                ('active', W.DWORD), ('terminated', W.DWORD)]


class _Job:
    def __init__(self):
        k = self.api = C.WinDLL('kernel32', use_last_error=True)
        handle, number, ptr = W.HANDLE, W.DWORD, C.c_void_p
        for name, args, result in (
            ('CreateJobObjectW', (ptr, W.LPCWSTR), handle),
            ('SetInformationJobObject', (handle, C.c_int, ptr, number), W.BOOL),
            ('QueryInformationJobObject', (handle, C.c_int, ptr, number, ptr), W.BOOL),
            ('AssignProcessToJobObject', (handle, handle), W.BOOL),
            ('TerminateJobObject', (handle, W.UINT), W.BOOL),
            ('CloseHandle', (handle,), W.BOOL),
        ):
            fn = getattr(k, name)
            fn.argtypes, fn.restype = args, result
        self.handle = self.check(k.CreateJobObjectW(None, None))
        limits = _ExtendedLimit()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            self.check(k.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def check(result):
        if not result:
            raise C.WinError(C.get_last_error())
        return result

    def assign(self, process):
        self.check(self.api.AssignProcessToJobObject(self.handle, process.sentinel))

    def stop(self, process):
        info = _Accounting()
        deadline = time.monotonic() + 1
        self.check(self.api.TerminateJobObject(self.handle, 1))
        while True:
            self.check(self.api.QueryInformationJobObject(self.handle, 1, C.byref(info), C.sizeof(info), None))
            if not info.active:
                process.join(max(0, deadline - time.monotonic()))
                if not process.is_alive():
                    return
            if time.monotonic() >= deadline:
                raise PCMTeardownError('audio process tree did not stop')
            time.sleep(.01)

    def close(self):
        self.check(self.api.CloseHandle(self.handle))


class _CancelFlag:
    def __init__(self, gate):
        self.gate = gate

    def is_set(self):
        return self.gate.value == 2


def isolated_worker_sink(resolve, ended, *, progressed=None, **process_options):
    """Build a PCMWorkerSink whose output and FFmpeg belong to a supervised job.

    Deliberately not registered with the server or GUI. PCM never crosses back
    into the parent; the supervisor consumes progress messages only.
    """
    from pcm_worker_sink import PCMWorkerSink

    def supervise(path, index, position, cancel, consume):
        play_isolated(path, index, position, cancel, on_progress=lambda: consume(None), **process_options)

    return PCMWorkerSink(resolve, lambda intent, _: progressed(intent) if progressed else None,
                         ended, decode=supervise, reports_progress=True)


class _ReleaseFlag:
    def __init__(self, gate):
        self.gate = gate

    def is_set(self):
        return self.gate.value == 3

    def wait(self, timeout):
        time.sleep(timeout)
        return self.is_set()


def _release_offset(frames, deadline, now):
    if deadline:
        elapsed = now - deadline
        if not 0 <= elapsed <= .25:
            raise PCMStreamError('PCM release outside timing window')
        return max(frames, int(elapsed * RATE))
    return frames


def _child(gate, status, run, path, index, position, prepared_mode, release_frames, release_deadline, test_output, audible):
    try:
        while gate.value == 0:  # Never open audio or spawn FFmpeg before job assignment.
            time.sleep(.01)
        if gate.value == 1:
            progress = lambda block: status.send_bytes(b'p')
            if prepared_mode:
                from types import SimpleNamespace
                from pcm_stream import stream_pcm
                decoder = stream_pcm
                if audible or test_output is not None:
                    from functools import partial
                    from default_pcm_output import play_default_pcm
                    decoder = partial(play_default_pcm, sd=test_output)
                decoder(path, index, position, _CancelFlag(gate), progress,
                        release=_ReleaseFlag(gate),
                        release_skip=lambda: _release_offset(release_frames.value, release_deadline.value,
                                                             time.monotonic()),
                        prepared=SimpleNamespace(set=lambda: status.send_bytes(b'r')))
            else:
                run(path, index, position, _CancelFlag(gate), progress)
            status.send_bytes(b'd')
    except PCMTeardownError:
        status.send_bytes(b't')
    except Exception:
        status.send_bytes(b'e')
    finally:
        status.close()


def play_isolated(path, index, position, cancel, *, stall_timeout=10, grace=.25,
                  on_progress=None, _run=None, silent_release=None, on_prepared=None,
                  _test_output=None, _diagnostic_audible=False):
    """Own one playback tree. A progress timeout never starts a replacement."""
    if sys.platform != 'win32':
        raise PCMStreamError('Windows audio process unavailable')
    if not 0 < stall_timeout <= 60 or not 0 <= grace <= .5:
        raise ValueError('invalid audio process timeout')
    if cancel.is_set():
        return
    if silent_release is not None and _run is not None:
        raise ValueError('silent preparation requires the fixed discard decoder')
    if _test_output is not None and silent_release is None:
        raise ValueError('test output requires gated preparation')
    if _diagnostic_audible is not False and (_diagnostic_audible is not True
            or silent_release is None or _test_output is not None):
        raise ValueError('audible diagnostic requires gated real output')
    if _run is None and silent_release is None:
        from default_pcm_output import play_default_pcm
        _run = play_default_pcm
    ctx = mp.get_context('spawn')
    gate = ctx.RawValue('b', 0)
    release_frames = ctx.RawValue('i', 0)
    release_deadline = ctx.RawValue('d', 0)
    receive, send = ctx.Pipe(duplex=False)
    job = None
    process = ctx.Process(target=_child, args=(gate, send, _run, path, index, position,
                                              silent_release is not None, release_frames, release_deadline,
                                              _test_output, _diagnostic_audible), daemon=True)
    assigned = False
    try:
        job = _Job()
        process.start()
        send.close()
        job.assign(process)
        assigned = True
        if cancel.is_set():
            return
        gate.value = 1
        deadline = time.monotonic() + stall_timeout
        cancel_deadline = None
        error = None
        completed = False
        reported_progress = False
        prepared = False
        while True:
            now = time.monotonic()
            if cancel.is_set():
                if cancel_deadline is None:
                    gate.value = 2
                    cancel_deadline = now + grace
                if now >= cancel_deadline:
                    return
            elif now >= deadline:
                raise PCMStreamError('audio helper stalled')
            elif prepared and gate.value == 1 and silent_release.is_set():
                frames = getattr(silent_release, 'skip_frames', 0)
                if type(frames) is not int or not 0 <= frames <= 12000:
                    raise PCMStreamError('invalid PCM release offset')
                release_frames.value = frames
                release_deadline.value = getattr(silent_release, 'monotonic_deadline', 0)
                if cancel.is_set():
                    gate.value = 2
                    cancel_deadline = time.monotonic() + grace
                    continue
                gate.value = 3
            try:
                if receive.poll(.025):
                    message = receive.recv_bytes(1)
                    if message == b'p':
                        deadline = time.monotonic() + stall_timeout
                        if not reported_progress and not cancel.is_set():
                            reported_progress = True
                            if on_progress is not None:
                                on_progress()
                    elif message == b'r' and silent_release is not None and not prepared:
                        prepared = True
                        deadline = time.monotonic() + stall_timeout
                        if on_prepared is not None and not cancel.is_set():
                            on_prepared()
                    elif message == b'd':
                        completed = True
                    else:
                        error = message
            except (EOFError, BrokenPipeError):
                process.join(.025)
                if process.exitcode is not None:
                    break
        if not cancel.is_set() and (error or process.exitcode or not completed):
            if error == b't':
                raise PCMTeardownError('audio helper reported unresolved teardown')
            raise PCMStreamError('audio helper failed')
    except OSError as exc:
        raise PCMStreamError('audio process unavailable') from exc
    finally:
        send.close()
        receive.close()
        try:
            if process.pid is not None:
                if assigned:
                    job.stop(process)
                else:
                    if process.is_alive():
                        process.kill()
                    process.join(1)
                    if process.is_alive():
                        raise PCMTeardownError('audio helper did not stop')
                process.close()
        except OSError as exc:
            raise PCMTeardownError('audio process cleanup unresolved') from exc
        finally:
            if job is not None:
                try:
                    job.close()
                except OSError as exc:
                    raise PCMTeardownError('audio job cleanup unresolved') from exc