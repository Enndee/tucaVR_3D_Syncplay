"""Host characterization of sounddevice's CFFI callback error return.

This intentionally does not construct a stream or open an audio endpoint. It
checks the installed sounddevice/CFFI callback convention in isolation only.
"""
import sys
import threading
import unittest

try:
    import sounddevice as sd
except ImportError:
    sd = None

from live_51_sink import LiveAc3Sink


@unittest.skipIf(sd is None, 'sounddevice is not installed in this interpreter')
class SoundDeviceCallbackBridgeTests(unittest.TestCase):
    def test_unexpected_callback_exception_returns_abort_and_is_unraisable(self):
        unraisable = []

        def fail_callback(*_args):
            raise RuntimeError('callback bridge sentinel')

        def output_bridge(_iptr, optr, frames, time_info, status, _userdata):
            outdata = sd._buffer(optr, frames, 6, 4)
            return sd._wrap_callback(fail_callback, outdata, frames, time_info, status)

        callback = sd._ffi.callback('PaStreamCallback', error=sd._lib.paAbort)(
            output_bridge)
        outdata = sd._ffi.new('char[]', 2 * 6 * 4)
        previous_hook = sys.unraisablehook
        try:
            sys.unraisablehook = unraisable.append
            result = callback(
                sd._ffi.NULL, outdata, 2, sd._ffi.NULL, 0, sd._ffi.NULL)
        finally:
            sys.unraisablehook = previous_hook

        self.assertEqual(result, sd._lib.paAbort)
        self.assertEqual(len(unraisable), 1)
        self.assertIs(unraisable[0].exc_type, RuntimeError)
        self.assertEqual(str(unraisable[0].exc_value), 'callback bridge sentinel')

    def test_sink_callback_lock_failure_silences_and_latches_worker_fault(self):
        failure_event = threading.Event()
        sink = LiveAc3Sink(
            'endpoint', 0, True, sd=sd,
            lookup=lambda _: ('endpoint', {}), failure_event=failure_event)

        class RaisingOnceLock:
            def __init__(self):
                self.inner = threading.Lock()
                self.raised = False

            def acquire(self, blocking=True):
                if not self.raised:
                    self.raised = True
                    raise RuntimeError('sink callback sentinel')
                return self.inner.acquire(blocking=blocking)

            def release(self):
                self.inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_args):
                self.release()
                return False

        sink.lock = RaisingOnceLock()
        unraisable = []

        def output_bridge(_iptr, optr, frames, time_info, status, _userdata):
            outdata = sd._buffer(optr, frames, 6, 4)
            return sd._wrap_callback(
                sink._callback, outdata, frames, time_info, status)

        callback = sd._ffi.callback('PaStreamCallback', error=sd._lib.paAbort)(
            output_bridge)
        outdata = sd._ffi.new('char[]', 2 * 6 * 4)
        outdata_buffer = sd._ffi.buffer(outdata, 2 * 6 * 4)
        outdata_buffer[:] = b'\xA5' * len(outdata_buffer)

        previous_hook = sys.unraisablehook
        try:
            sys.unraisablehook = unraisable.append
            result = callback(
                sd._ffi.NULL, outdata, 2, sd._ffi.NULL, 0, sd._ffi.NULL)
        finally:
            sys.unraisablehook = previous_hook
            sink.close()

        self.assertEqual(result, sd._lib.paContinue)
        self.assertEqual(bytes(outdata_buffer), bytes(2 * 6 * 4))
        self.assertEqual(unraisable, [])
        self.assertIsNone(sink.error)
        self.assertFalse(failure_event.is_set())
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason, 'audio callback PCM lock failed')

    def test_pcm_lock_contention_through_cffi_stays_silent_and_latches_fault(self):
        failure_event = threading.Event()
        sink = LiveAc3Sink(
            'endpoint', 0, True, sd=sd,
            lookup=lambda _: ('endpoint', {}), failure_event=failure_event)
        pcm_block = bytearray(b'\x01' * 48)
        sink.pcm.append(pcm_block)
        pcm_lock = threading.Lock()
        sink.lock = pcm_lock

        def output_bridge(_iptr, optr, frames, time_info, status, _userdata):
            outdata = sd._buffer(optr, frames, 6, 4)
            return sd._wrap_callback(
                sink._callback, outdata, frames, time_info, status)

        callback = sd._ffi.callback('PaStreamCallback', error=sd._lib.paAbort)(
            output_bridge)
        outdata = sd._ffi.new('char[]', 2 * 6 * 4)
        outdata_buffer = sd._ffi.buffer(outdata, 2 * 6 * 4)
        outdata_buffer[:] = b'\xA5' * len(outdata_buffer)

        pcm_lock.acquire()
        try:
            result = callback(
                sd._ffi.NULL, outdata, 2, sd._ffi.NULL, 0, sd._ffi.NULL)
        finally:
            pcm_lock.release()

        self.assertEqual(result, sd._lib.paContinue)
        self.assertEqual(bytes(outdata_buffer), bytes(2 * 6 * 4))
        self.assertEqual(list(sink.pcm), [pcm_block])
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason,
                         'audio callback PCM contention')
        self.assertFalse(failure_event.is_set())
        sink.close()

    def test_unexpected_sink_callback_error_silences_aborts_and_latches_worker_fault(self):
        class BrokenRouteEvent:
            def is_set(self):
                raise RuntimeError('route event sentinel')

        sink = LiveAc3Sink(
            'endpoint', 0, True, sd=sd, lookup=lambda _: ('endpoint', {}),
            route_cancel=BrokenRouteEvent())

        def output_bridge(_iptr, optr, frames, time_info, status, _userdata):
            outdata = sd._buffer(optr, frames, 6, 4)
            return sd._wrap_callback(
                sink._callback, outdata, frames, time_info, status)

        callback = sd._ffi.callback('PaStreamCallback', error=sd._lib.paAbort)(
            output_bridge)
        outdata = sd._ffi.new('char[]', 2 * 6 * 4)
        outdata_buffer = sd._ffi.buffer(outdata, 2 * 6 * 4)
        outdata_buffer[:] = b'\xA5' * len(outdata_buffer)
        unraisable = []
        previous_hook = sys.unraisablehook
        try:
            sys.unraisablehook = unraisable.append
            result = callback(
                sd._ffi.NULL, outdata, 2, sd._ffi.NULL, 0, sd._ffi.NULL)
        finally:
            sys.unraisablehook = previous_hook
            sink.close()

        self.assertEqual(result, sd._lib.paAbort)
        self.assertEqual(bytes(outdata_buffer), bytes(2 * 6 * 4))
        self.assertEqual(len(unraisable), 1)
        self.assertIs(unraisable[0].exc_type, RuntimeError)
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason,
                         'audio callback raised unexpectedly')

    def test_unexpected_sink_error_after_pcm_copy_resilences_full_cffi_buffer(self):
        class RevokeAfterCopyEvent:
            def __init__(self):
                self.checks = 0

            def is_set(self):
                self.checks += 1
                if self.checks == 3:
                    raise RuntimeError('post-copy route check sentinel')
                return False

        sink = LiveAc3Sink(
            'endpoint', 0, True, sd=sd, lookup=lambda _: ('endpoint', {}),
            route_cancel=RevokeAfterCopyEvent())
        sink.pcm.append(bytearray(b'\x01' * (2 * 6 * 4)))

        def output_bridge(_iptr, optr, frames, time_info, status, _userdata):
            outdata = sd._buffer(optr, frames, 6, 4)
            return sd._wrap_callback(
                sink._callback, outdata, frames, time_info, status)

        callback = sd._ffi.callback('PaStreamCallback', error=sd._lib.paAbort)(
            output_bridge)
        outdata = sd._ffi.new('char[]', 2 * 6 * 4)
        outdata_buffer = sd._ffi.buffer(outdata, 2 * 6 * 4)
        outdata_buffer[:] = b'\xA5' * len(outdata_buffer)
        unraisable = []
        previous_hook = sys.unraisablehook
        try:
            sys.unraisablehook = unraisable.append
            result = callback(
                sd._ffi.NULL, outdata, 2, sd._ffi.NULL, 0, sd._ffi.NULL)
        finally:
            sys.unraisablehook = previous_hook
            sink.close()

        self.assertEqual(result, sd._lib.paAbort)
        self.assertEqual(bytes(outdata_buffer), bytes(2 * 6 * 4))
        self.assertEqual(len(unraisable), 1)
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason,
                         'audio callback raised unexpectedly')

    def test_explicit_stop_and_abort_map_to_portaudio_results(self):
        cases = (
            (sd.CallbackStop, sd._lib.paComplete),
            (sd.CallbackAbort, sd._lib.paAbort),
        )
        for exception_type, expected in cases:
            with self.subTest(exception=exception_type.__name__):
                def raise_control(*_args):
                    raise exception_type()

                result = sd._wrap_callback(raise_control, bytearray(), 0, None, 0)
                self.assertEqual(result, expected)


if __name__ == '__main__':
    unittest.main()