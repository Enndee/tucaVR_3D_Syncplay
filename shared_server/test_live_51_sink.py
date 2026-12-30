import queue
import shutil
import struct
import subprocess
import time
import unittest
import threading
from unittest import mock

from live_51_sink import LiveAc3Sink, CHUNK
from output_51_test import make_test_pcm
from quest_audio_receiver import UNKNOWN_TS, validate_ac3
from test_output_51_test import FakeSD


class Stream:
    def __init__(self, **kwargs):
        self.callback = kwargs['callback']
        self.finished_callback = kwargs['finished_callback']
        self.aborted = False
        self.abort_completed = False
        self.close_observed_abort = False
    def start(self):
        pass
    def abort(self):
        self.aborted = True
        self.abort_completed = True
    def close(self):
        self.close_observed_abort = self.aborted and self.abort_completed


class CallbackStop(Exception):
    pass


class DrainSD(FakeSD):
    CallbackStop = CallbackStop


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.sd = FakeSD()
        self.sd.RawOutputStream = lambda **kw: Stream(**kw)
        self.lookup = lambda _: ('Denon (NVIDIA)', {})

    def sink(self, **kwargs):
        sd = kwargs.pop('sd', self.sd)
        return LiveAc3Sink('endpoint', 0, True, sd=sd, lookup=self.lookup, **kwargs)

    def test_explicit_consent_and_no_open_on_construct(self):
        with self.assertRaises(ValueError):
            LiveAc3Sink('endpoint', 0)
        sink = self.sink()
        self.assertIsNone(sink.stream)
        with self.assertRaises(RuntimeError):
            sink.write(b'x')
        sink.close()
        sink.close()

    def test_start_revoked_during_settings_check_does_not_open_resources(self):
        cancel = threading.Event()
        self.sd.check_output_settings = mock.Mock(side_effect=lambda **_: cancel.set())
        self.sd.RawOutputStream = mock.Mock()
        sink = self.sink(route_cancel=cancel, ffmpeg='fixture')
        with mock.patch('live_51_sink.subprocess.Popen') as launch:
            with self.assertRaisesRegex(RuntimeError, 'route cancelled'):
                sink.start()
        self.sd.check_output_settings.assert_called_once()
        launch.assert_not_called()
        self.sd.RawOutputStream.assert_not_called()
        self.assertTrue(sink.closed)

    def test_wrong_endpoint_rejected_before_open(self):
        sink = LiveAc3Sink('endpoint', 0, True, sd=self.sd, ffmpeg='ffmpeg',
                           lookup=lambda _: ('Other', {}))
        with self.assertRaises(ValueError):
            sink.start()
        self.assertIsNone(sink.stream)

    def test_cancelled_route_callback_silences_queued_pcm_before_close(self):
        cancel = threading.Event()
        sink = self.sink(route_cancel=cancel)
        self.addCleanup(sink.close)
        sink.pcm.append(bytearray(b'\x01' * CHUNK))
        result = bytearray(48)
        sink._callback(result, 2, None, None)
        self.assertEqual(result, b'\x01' * 48)
        cancel.set()
        sink._callback(result, 2, None, None)
        self.assertEqual(result, bytes(48))
        self.assertTrue(sink.pcm)
        self.assertFalse(sink.closed)

    def test_cancel_after_final_callback_check_cannot_recall_current_buffer(self):
        class CancelAfterFinalCallbackCheck(threading.Event):
            def __init__(self):
                super().__init__()
                self.checks = 0

            def is_set(self):
                self.checks += 1
                result = super().is_set()
                if self.checks == 3:
                    super().set()
                return result

        cancel = CancelAfterFinalCallbackCheck()
        sink = self.sink(route_cancel=cancel)
        self.addCleanup(sink.close)
        sink.pcm.append(bytearray(b'\x01' * CHUNK))
        result = bytearray(48)

        sink._callback(result, 2, None, None)

        self.assertEqual(cancel.checks, 3)
        self.assertTrue(cancel.is_set())
        self.assertEqual(result, b'\x01' * 48)
        next_result = bytearray(48)
        sink._callback(next_result, 2, None, None)
        self.assertEqual(next_result, bytes(48))

    def test_callback_lock_contention_silences_without_consuming_or_resuming_pcm(self):
        class ObservedLock:
            def __init__(self):
                self.lock = threading.Lock()

            def acquire(self, blocking=True):
                return self.lock.acquire(blocking=blocking)

            def release(self):
                self.lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_args):
                self.release()
                return False

        sink = self.sink()
        self.addCleanup(sink.close)
        sink.pcm.append(bytearray(b'\x01' * CHUNK))
        observed_lock = ObservedLock()
        sink.lock = observed_lock
        result = bytearray(48)
        callback_done = threading.Event()

        def invoke_callback():
            sink._callback(result, 2, None, None)
            callback_done.set()

        observed_lock.lock.acquire()
        callback_thread = threading.Thread(target=invoke_callback)
        try:
            callback_thread.start()
            self.assertTrue(callback_done.wait(timeout=1),
                            'callback waited for the held PCM lock')
        finally:
            observed_lock.lock.release()
        callback_thread.join(timeout=1)

        self.assertFalse(callback_thread.is_alive(), 'callback did not finish after lock release')
        self.assertTrue(callback_done.is_set())
        self.assertEqual(result, bytes(48))
        self.assertEqual(len(sink.pcm), 1)
        self.assertEqual(len(sink.pcm[0]), CHUNK)
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason, 'audio callback PCM contention')
        sink._callback(result, 2, None, None)
        self.assertEqual(result, bytes(48))
        self.assertEqual(len(sink.pcm), 1)

    def test_callback_silence_and_flush(self):
        sink = self.sink()
        sink.pcm.append(bytearray(b'\x01' * CHUNK))
        result = bytearray(48)
        sink._callback(result, 2, None, None)
        self.assertEqual(result, b'\x01' * 48)
        sink.close()
        sink._callback(result, 2, None, None)
        self.assertEqual(result, bytes(48))
        self.assertFalse(sink.pcm)

    def test_graceful_drain_waits_for_decoder_pcm_callback_and_finished_signal(self):
        sink = self.sink(sd=DrainSD())
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)

        class Stdin:
            closed = False
            def close(self):
                self.closed = True

        class Stdout:
            reads = 0
            def read(self, _size):
                self.reads += 1
                return bytes(CHUNK) if self.reads == 1 else b''

        sink.process = type('Process', (), {
            'stdin': Stdin(), 'stdout': Stdout(), 'poll': lambda self: None,
            'wait': lambda self, timeout=None: 0,
        })()
        drain_result = []
        drain_errors = []

        def drain():
            try:
                drain_result.append(sink.drain(timeout=2))
            except Exception as exc:
                drain_errors.append(exc)

        drain_thread = threading.Thread(target=drain)
        drain_thread.start()
        deadline = time.monotonic() + 1
        while not sink.draining.is_set() and time.monotonic() < deadline:
            time.sleep(.001)
        feed_thread = threading.Thread(target=sink._feed)
        read_thread = threading.Thread(target=sink._read)
        feed_thread.start()
        read_thread.start()
        self.assertTrue(sink.decoder_eof.wait(1))
        self.assertTrue(sink.feed_done.wait(1))
        output = bytearray(CHUNK)
        with self.assertRaises(CallbackStop):
            sink._callback(output, 1536, None, None)
        sink._stream_finished()
        drain_thread.join(timeout=2)
        feed_thread.join(timeout=1)
        read_thread.join(timeout=1)

        self.assertFalse(drain_thread.is_alive())
        self.assertFalse(drain_errors)
        self.assertEqual(drain_result, [True])
        self.assertTrue(sink.drained)
        self.assertFalse(sink.stream.aborted)

    def test_route_revoked_at_final_drain_signal_cannot_complete(self):
        cancel = threading.Event()
        sink = self.sink(route_cancel=cancel)
        self.addCleanup(sink.close)
        sink.started = True
        sink.stream = mock.Mock()
        sink.process = mock.Mock()
        sink.process.poll.return_value = 0
        sink.feed_done.set()
        sink.decoder_eof.set()
        sink.callback_stop_requested = True

        def finish_and_revoke(timeout):
            sink._stream_finished()
            cancel.set()

        with mock.patch.object(sink.stream_finished, 'wait', side_effect=finish_and_revoke) as wait:
            with self.assertRaisesRegex(RuntimeError, 'drain cancelled'):
                sink.drain()
        wait.assert_called_once()
        self.assertTrue(sink.stream_finished.is_set())
        self.assertFalse(sink.drained)
        self.assertFalse(sink.closed)

    def test_callback_stop_requires_decoder_eof_and_consumed_pcm(self):
        sink = self.sink(sd=DrainSD())
        sink.draining.set()
        sink.pcm.append(bytearray(b'\x01' * 48))
        output = bytearray(48)

        sink._callback(output, 2, None, None)
        self.assertFalse(sink.stream_finished.is_set())

        sink.decoder_eof.set()
        sink.pcm.append(bytearray(b'\x01' * 48))
        with self.assertRaises(CallbackStop):
            sink._callback(output, 2, None, None)
        self.assertFalse(sink.pcm)

    def test_backend_finish_without_callback_stop_cannot_complete_drain(self):
        sink = self.sink(sd=DrainSD())
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)
        sink.process = mock.Mock(stdin=None, stdout=None)
        sink.process.poll.return_value = 0
        sink.feed_done.set()
        sink.decoder_eof.set()
        sink.stream.finished_callback()
        with self.assertRaisesRegex(RuntimeError, 'audio stream finished without clean stop'):
            sink.drain()
        self.assertFalse(sink.stream_finished.is_set())
        self.assertFalse(sink.drained)
        self.assertTrue(sink.stream.aborted)

    def test_write_after_drain_boundary_is_rejected(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink()
        sink.started = True
        sink.draining.set()
        with self.assertRaisesRegex(RuntimeError, 'draining'):
            sink.write(frame)
        self.assertTrue(sink.encoded.empty())

    def test_feed_rechecks_queue_after_drain_boundary_before_closing_stdin(self):
        sink = self.sink()
        sink.started = True
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        stdin = mock.Mock()
        stdin.write.side_effect = lambda data: len(data)
        sink.process = mock.Mock(stdin=stdin)
        get = sink.encoded.get

        def get_across_boundary(*args, **kwargs):
            # Simulate the producer winning between the empty read and the
            # drain fence, before the feeder handles the empty result.
            sink.write(frame)
            with sink.encoded_lock:
                sink.draining.set()
            raise queue.Empty

        responses = iter((get_across_boundary, get, get))
        with mock.patch.object(sink.encoded, 'get',
                               side_effect=lambda *args, **kwargs: next(responses)(*args, **kwargs)):
            sink._feed()

        self.assertEqual(stdin.mock_calls, [mock.call.write(frame), mock.call.close()])
        self.assertEqual(sink.encoded_queued_bytes, 0)
        self.assertTrue(sink.feed_done.is_set())

    def test_drain_timeout_aborts_and_does_not_claim_success(self):
        sink = self.sink(sd=DrainSD())
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)
        sink.process = type('Process', (), {
            'stdin': None, 'stdout': None, 'poll': lambda self: 0,
            'wait': lambda self, timeout=None: 0,
        })()
        with self.assertRaisesRegex(RuntimeError, 'drain timeout'):
            sink.drain(timeout=.01)
        self.assertTrue(sink.stopped.is_set())
        self.assertFalse(sink.drained)
        self.assertTrue(sink.stream.aborted)

    def test_receiver_cancel_exits_inflight_drain_without_claiming_success(self):
        sink = self.sink(sd=DrainSD())
        self.addCleanup(sink.close)
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)
        sink.process = type('Process', (), {
            'stdin': None, 'stdout': None, 'poll': lambda self: 0,
            'wait': lambda self, timeout=None: 0,
        })()
        sink.feed_done.set()
        sink.decoder_eof.set()
        cancel = threading.Event()
        with mock.patch.object(sink.stream_finished, 'wait', side_effect=lambda _: cancel.set()) as wait:
            with self.assertRaisesRegex(RuntimeError, 'audio drain cancelled'):
                sink.drain_with_cancel(cancel)
            wait.assert_called_once()
        self.assertFalse(sink.drained)
        self.assertFalse(sink.closed)
        sink.close()
        self.assertTrue(sink.stream.aborted)

    def test_explicit_close_aborts_inflight_drain_without_waiting_for_timeout(self):
        sink = self.sink(sd=DrainSD())
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)
        sink.process = type('Process', (), {
            'stdin': None, 'stdout': None, 'poll': lambda self: 0,
            'wait': lambda self, timeout=None: 0,
        })()
        sink.feed_done.set()
        sink.decoder_eof.set()
        drain_errors = []

        def drain():
            try:
                sink.drain(timeout=5)
            except Exception as exc:
                drain_errors.append(exc)

        drain_thread = threading.Thread(target=drain)
        drain_thread.start()
        deadline = time.monotonic() + 1
        while not sink.draining.is_set() and time.monotonic() < deadline:
            time.sleep(.001)
        self.assertTrue(sink.draining.is_set())

        close_started = time.monotonic()
        sink.close()
        drain_thread.join(timeout=1)

        self.assertFalse(drain_thread.is_alive(), 'close did not wake the drain waiter')
        self.assertLess(time.monotonic() - close_started, 1)
        self.assertEqual(len(drain_errors), 1)
        self.assertIn('audio drain failed', str(drain_errors[0]))
        self.assertTrue(sink.stream.aborted)
        self.assertFalse(sink.drained)

    def test_nonzero_decoder_exit_during_drain_fails_without_waiting_for_timeout(self):
        sink = self.sink(sd=DrainSD())
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)

        class Stdout:
            def read(self, _size):
                return b''
            def close(self):
                pass
        process = type('Process', (), {
            'stdin': mock.Mock(), 'stdout': Stdout(), 'poll': lambda self: 9,
            'wait': lambda self, timeout=None: 9,
        })()
        sink.process = process
        drain_errors = []

        def drain():
            try:
                sink.drain(timeout=1)
            except Exception as exc:
                drain_errors.append(exc)

        drain_thread = threading.Thread(target=drain)
        drain_thread.start()
        deadline = time.monotonic() + 1
        while not sink.draining.is_set() and time.monotonic() < deadline:
            time.sleep(.001)
        self.assertTrue(sink.draining.is_set())
        read_thread = threading.Thread(target=sink._read)
        read_thread.start()
        drain_thread.join(timeout=1)
        read_thread.join(timeout=1)
        self.assertFalse(drain_thread.is_alive())
        self.assertEqual(len(drain_errors), 1)
        self.assertIn('decoder exited unsuccessfully', str(drain_errors[0]))
        self.assertFalse(read_thread.is_alive())
        self.assertFalse(sink.decoder_eof.is_set())
        self.assertTrue(sink.stream.aborted)
        self.assertTrue(sink.stream.close_observed_abort)

    def test_callback_failure_wakes_drain_wait_immediately(self):
        sink = self.sink(sd=DrainSD())
        sink.started = True
        sink.stream = Stream(callback=sink._callback, finished_callback=sink._stream_finished)
        sink.process = type('Process', (), {
            'stdin': None, 'stdout': None, 'poll': lambda self: 0,
            'wait': lambda self, timeout=None: 0,
        })()
        sink.feed_done.set()
        sink.decoder_eof.set()
        result = []

        def wait_for_drain():
            try:
                sink.drain(timeout=2)
            except Exception as exc:
                result.append(exc)

        thread = threading.Thread(target=wait_for_drain)
        thread.start()
        deadline = time.monotonic() + 1
        while not sink.draining.is_set() and time.monotonic() < deadline:
            time.sleep(.001)
        self.assertTrue(sink.draining.is_set())
        sink._fail('audio output underflow')
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIn('audio output underflow', str(result[0]))
        self.assertFalse(sink.drained)
        self.assertTrue(sink.stream.aborted)
        self.assertTrue(sink.stream.close_observed_abort)

    def test_output_underflow_fails_closed_instead_of_playing_queued_audio(self):
        sink = self.sink()
        sink.pcm.append(bytearray(b'\x01' * CHUNK))
        result = bytearray(48)
        status = mock.Mock(output_underflow=True)
        sink._callback(result, 2, None, status)
        self.assertEqual(result, bytes(48))
        self.assertIsNone(sink.error)
        self.assertFalse(sink.stopped.is_set())
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason, 'audio output underflow')
        sink._callback(result, 2, None, None)
        self.assertEqual(result, bytes(48))
        self.assertEqual(len(sink.pcm), 1)
        sink.close()
        self.assertFalse(sink.pcm)

    def test_underflow_callback_latches_fault_without_taking_lifecycle_lock(self):
        sink = self.sink()
        completed = threading.Event()
        result = bytearray(48)

        class TrackingLock:
            def __init__(self):
                self.inner = threading.Lock()

            def acquire(self):
                return self.inner.acquire()

            def release(self):
                self.inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_):
                self.release()

        sink.lifecycle_lock = TrackingLock()
        status = mock.Mock(output_underflow=True)

        def invoke_callback():
            sink._callback(result, 2, None, status)
            completed.set()

        sink.lifecycle_lock.acquire()
        thread = threading.Thread(target=invoke_callback)
        try:
            thread.start()
            self.assertTrue(completed.wait(1),
                            'underflow callback waited for the lifecycle lock')
        finally:
            sink.lifecycle_lock.release()
        thread.join(timeout=1)

        self.assertFalse(thread.is_alive(), 'callback did not finish after lifecycle lock release')
        self.assertTrue(completed.is_set())
        self.assertEqual(result, bytes(48))
        self.assertIsNone(sink.error)
        self.assertFalse(sink.stopped.is_set())
        self.assertTrue(sink.callback_fault)
        self.assertEqual(sink.callback_fault_reason, 'audio output underflow')
        sink.close()

    def test_encoded_overflow_fails_closed(self):
        sink = self.sink(encoded_capacity=1)
        sink.started = True
        # Complete syntactically valid 48 kHz 32 kbps 3/2+LFE AC-3 frame.
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink.write(frame)
        with self.assertRaisesRegex(RuntimeError, 'overflow'):
            sink.write(frame)
        self.assertTrue(sink.stopped.is_set())
        sink.close()
        self.assertTrue(sink.encoded.empty())

    def test_encoded_aggregate_byte_overflow_fails_closed(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink(encoded_capacity=8, encoded_byte_capacity=len(frame) + 4)
        sink.started = True
        sink.write(frame)
        self.assertEqual(sink.encoded_queued_bytes, len(frame))
        with self.assertRaisesRegex(RuntimeError, 'overflow'):
            sink.write(frame)
        self.assertTrue(sink.stopped.is_set())
        self.assertEqual(sink.encoded_queued_bytes, len(frame))
        sink.close()
        self.assertTrue(sink.encoded.empty())
        self.assertEqual(sink.encoded_queued_bytes, 0)

    def test_encoded_queue_budget_released_when_worker_dequeues(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink(encoded_capacity=2, encoded_byte_capacity=len(frame))
        sink.started = True
        sink.write(frame)
        data, _ = sink.encoded.get_nowait()
        with sink.encoded_lock:
            sink.encoded_queued_bytes -= len(data)
        sink.write(frame)
        self.assertEqual(sink.encoded_queued_bytes, len(frame))
        sink.close()
        self.assertEqual(sink.encoded_queued_bytes, 0)

    def test_write_waiting_for_queue_lock_is_rejected_after_shutdown_starts(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink()
        sink.started = True
        entered = threading.Event()
        blocked_attempt = threading.Event()
        result = []

        class TrackingLock:
            def __init__(self):
                self.inner = threading.Lock()

            def acquire(self):
                if threading.current_thread() is not threading.main_thread():
                    blocked_attempt.set()
                return self.inner.acquire()

            def release(self):
                self.inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_):
                self.release()

        sink.encoded_lock = TrackingLock()

        def writer():
            entered.set()
            try:
                sink.write(frame)
            except Exception as exc:
                result.append(exc)

        sink.encoded_lock.acquire()
        thread = threading.Thread(target=writer)
        thread.start()
        self.assertTrue(entered.wait(1))
        self.assertTrue(blocked_attempt.wait(1))
        sink.stopped.set()
        sink.encoded_lock.release()
        thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], RuntimeError)
        self.assertTrue(sink.encoded.empty())
        self.assertEqual(sink.encoded_queued_bytes, 0)
        sink.close()

    def test_decoded_pcm_waiting_for_lock_is_rejected_after_shutdown_starts(self):
        sink = self.sink()
        entered = threading.Event()
        blocked_attempt = threading.Event()

        class TrackingLock:
            def __init__(self):
                self.inner = threading.Lock()

            def acquire(self):
                if threading.current_thread() is not threading.main_thread():
                    blocked_attempt.set()
                return self.inner.acquire()

            def release(self):
                self.inner.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *_):
                self.release()

        class Stdout:
            def __init__(self):
                self.reads = 0

            def read(self, _size):
                self.reads += 1
                if self.reads == 1:
                    entered.set()
                    return bytes(CHUNK)
                return b''

            def close(self):
                pass

        process = type('Process', (), {
            'stdout': Stdout(), 'stdin': None,
            'poll': lambda self: 0,
            'wait': lambda self, timeout=None: 0,
        })()
        sink.process = type('Process', (), {
            'stdin': None, 'stdout': None, 'poll': lambda self: 0,
            'wait': lambda self, timeout=None: 0,
        })()
        sink.lock = TrackingLock()
        sink.process = process
        sink.lock.acquire()
        thread = threading.Thread(target=sink._read)
        thread.start()
        self.assertTrue(entered.wait(1))
        self.assertTrue(blocked_attempt.wait(1))
        sink.stopped.set()
        sink.lock.release()
        thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertFalse(sink.pcm)
        self.assertIsNone(sink.error)
        sink.close()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg unavailable')
    def test_paced_frames_produce_pcm_before_one_second(self):
        ffmpeg = shutil.which('ffmpeg')
        encoded = subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
            'anullsrc=r=48000:cl=5.1(side)', '-t', '2', '-c:a', 'ac3', '-b:a',
            '448k', '-f', 'ac3', 'pipe:1'], capture_output=True, check=True, timeout=15).stdout
        frame_size = 448 * 4
        self.assertGreaterEqual(len(encoded), frame_size * 30)
        sink = self.sink(ffmpeg=ffmpeg, pcm_capacity=64).start()
        try:
            start = time.monotonic()
            for i in range(30):
                sink.write(encoded[i * frame_size:(i + 1) * frame_size])
                time.sleep(.032)
                if sink.pcm or sink.error:
                    break
            self.assertIsNone(sink.error)
            self.assertTrue(sink.pcm, 'no PCM within 30 paced AC-3 frames')
            self.assertLess(time.monotonic() - start, 1.2)
        finally:
            sink.close()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg unavailable')
    def test_partial_thread_start_failure_cleans_up(self):
        sink = self.sink(ffmpeg=shutil.which('ffmpeg'))
        with mock.patch('threading.Thread.start', side_effect=RuntimeError('thread start failed')):
            with self.assertRaisesRegex(RuntimeError, 'thread start failed'):
                sink.start()
        self.assertIsNotNone(sink.process.poll())
        self.assertTrue(sink.stream.aborted)
        self.assertTrue(sink.process.stdin.closed)
        self.assertTrue(sink.process.stdout.closed)

    def test_pipe_close_failure_still_clears_queues_and_other_pipe(self):
        sink = self.sink()
        process = mock.Mock()
        process.poll.return_value = 0
        process.stdin.close.side_effect = OSError('broken pipe close')
        sink.process = process
        sink.pcm.append(bytearray(CHUNK))
        sink.encoded.put(b'queued')
        with self.assertRaisesRegex(RuntimeError, 'broken pipe close'):
            sink.close()
        process.stdout.close.assert_called_once()
        self.assertFalse(sink.pcm)
        self.assertTrue(sink.encoded.empty())

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg unavailable')
    def test_real_decoder_feeds_mock_output_and_aborts(self):
        ffmpeg = shutil.which('ffmpeg')
        encoded = subprocess.run([ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', '48000',
            '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3', '-f', 'ac3', 'pipe:1'],
            input=make_test_pcm(), capture_output=True, check=True, timeout=15).stdout
        validate_ac3(encoded)
        sink = self.sink(ffmpeg=ffmpeg, pcm_capacity=64).start()
        try:
            sink.write_packet(encoded, route_epoch=7, generation=3, pts=90_000,
                              dts=UNKNOWN_TS, time_base_num=1, time_base_den=90_000)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not sink.pcm and not sink.error:
                with sink.lock:
                    has_pcm = bool(sink.pcm)
                if has_pcm:
                    break
                time.sleep(.01)
            self.assertIsNone(sink.error)
            self.assertTrue(sink.pcm, 'decoder produced no streaming PCM')
            result = bytearray(CHUNK)
            sink._callback(result, 1536, None, None)
            self.assertLessEqual(max(abs(v[0]) for v in struct.iter_unpack('<f', result)), .100001)
        finally:
            sink.close()
        self.assertTrue(sink.stream.aborted)
        self.assertTrue(all(not thread.is_alive() for thread in sink.threads))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg unavailable')
    def test_graceful_decoder_eof_flushes_all_encoded_ac3_sample_frames(self):
        ffmpeg = shutil.which('ffmpeg')
        encoded = subprocess.run([ffmpeg, '-v', 'error', '-f', 'f32le', '-ar', '48000',
            '-channel_layout', '5.1(side)', '-i', 'pipe:0', '-c:a', 'ac3', '-f', 'ac3', 'pipe:1'],
            input=make_test_pcm(), capture_output=True, check=True, timeout=15).stdout
        encoded_frames = validate_ac3(encoded)
        self.assertEqual(encoded_frames, 47)

        sd = DrainSD()
        sd.RawOutputStream = lambda **kwargs: Stream(**kwargs)
        sink = self.sink(sd=sd, ffmpeg=ffmpeg, pcm_capacity=64).start()
        self.addCleanup(sink.close)
        self.assertIsNotNone(sink.process)
        self.assertIsNone(sink.process.poll(), 'decoder did not remain active for streaming input')
        self.assertEqual(len(sink.threads), 2)
        sink.write_packet(encoded, route_epoch=1, generation=1, pts=0,
                          dts=UNKNOWN_TS, time_base_num=1, time_base_den=48_000)

        drain_result = []
        drain_errors = []

        def drain():
            try:
                drain_result.append(sink.drain(timeout=5))
            except Exception as exc:
                drain_errors.append(exc)

        drain_thread = threading.Thread(target=drain)
        drain_thread.start()
        self.assertTrue(sink.decoder_eof.wait(5), 'decoder did not reach EOF')
        self.assertTrue(sink.feed_done.is_set(), 'feeder did not finish')
        self.assertIsNone(sink.error)
        self.assertEqual(sink.process.poll(), 0)
        with sink.lock:
            decoded_blocks = sum(len(block) for block in sink.pcm) // CHUNK
            decoded_sample_frames = sum(len(block) for block in sink.pcm) // 24
        self.assertEqual(decoded_blocks, encoded_frames)
        self.assertEqual(decoded_sample_frames, encoded_frames * 1536)

        callback_stopped = False
        for index in range(decoded_blocks):
            try:
                sink._callback(bytearray(CHUNK), 1536, None, None)
            except CallbackStop:
                self.assertEqual(index, decoded_blocks - 1)
                callback_stopped = True
                break
        self.assertTrue(callback_stopped, 'final PCM callback did not request graceful stop')
        sink._stream_finished()
        drain_thread.join(timeout=2)

        self.assertFalse(drain_thread.is_alive())
        self.assertFalse(drain_errors)
        self.assertEqual(drain_result, [True])
        self.assertTrue(sink.drained)
        sink.close()
        self.assertTrue(sink.process.stdout.closed)

    def test_revocation_during_validation_does_not_reserve_queue_space(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        cancel = threading.Event()
        sink = self.sink(route_cancel=cancel)
        self.addCleanup(sink.close)
        sink.started = True

        def validate_and_revoke(data):
            count = validate_ac3(data)
            cancel.set()
            return count

        with mock.patch('live_51_sink.validate_ac3', side_effect=validate_and_revoke) as validate:
            with self.assertRaisesRegex(RuntimeError, 'route cancelled'):
                sink.write_packet(frame, route_epoch=1, generation=1, pts=0, dts=0,
                                  time_base_num=1, time_base_den=90_000)
        validate.assert_called_once_with(frame)
        self.assertTrue(sink.encoded.empty())
        self.assertEqual(sink.encoded_queued_bytes, 0)
        self.assertIsNone(sink._timed_identity)

    def test_timed_packet_metadata_is_validated_before_queue_admission(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink()
        sink.started = True
        invalid = (
            dict(route_epoch=True, generation=1, pts=0, dts=0,
                 time_base_num=1, time_base_den=48_000),
            dict(route_epoch=1, generation=True, pts=0, dts=0,
                 time_base_num=1, time_base_den=48_000),
            dict(route_epoch=1, generation=1, pts=-(1 << 63), dts=0,
                 time_base_num=1, time_base_den=48_000),
            dict(route_epoch=1, generation=1, pts=0, dts=0,
                 time_base_num=0, time_base_den=48_000),
        )
        for metadata in invalid:
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                sink.write_packet(frame, **metadata)
            self.assertTrue(sink.encoded.empty())
            self.assertEqual(sink.encoded_queued_bytes, 0)
        sink.close()

    def test_timed_admission_rejects_identity_changes_even_after_queue_empties(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink()
        self.addCleanup(sink.close)
        sink.started = True
        timing = dict(route_epoch=9, generation=1, pts=100, dts=100,
                      time_base_num=1, time_base_den=90_000)
        sink.write_packet(frame, **timing)
        with sink.encoded_lock:
            sink.encoded.get_nowait()
            sink.encoded_queued_bytes -= len(frame)
        for changed in (dict(route_epoch=10), dict(generation=2),
                        dict(time_base_num=2), dict(time_base_den=48_000)):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'does not belong'):
                sink.write_packet(frame, **(timing | changed))
            self.assertTrue(sink.encoded.empty())
            self.assertEqual(sink.encoded_queued_bytes, 0)
        sink.write_packet(frame, **(timing | dict(pts=3_000, dts=3_000)))
        self.assertEqual(sink.encoded_queued_bytes, len(frame))

    def test_decoder_read_discards_revoked_pcm_and_does_not_report_clean_eof(self):
        for revoke_at in ('read', 'wait'):
            with self.subTest(revoke_at=revoke_at):
                cancel = threading.Event()
                sink = self.sink(route_cancel=cancel)
                self.addCleanup(sink.close)
                sink.draining.set()
                process = mock.Mock()
                process.poll.return_value = 0
                sink.process = process

                def read(size):
                    if revoke_at == 'read':
                        cancel.set()
                        return bytes(size)
                    return b''

                def wait(timeout):
                    cancel.set()
                    return 0

                process.stdout.read.side_effect = read
                process.wait.side_effect = wait
                sink._read()
                process.stdout.read.assert_called_once_with(CHUNK)
                if revoke_at == 'wait':
                    process.wait.assert_called_once_with(timeout=3)
                else:
                    process.wait.assert_not_called()
                self.assertTrue(cancel.is_set())
                self.assertFalse(sink.pcm)
                self.assertFalse(sink.decoder_eof.is_set())
                self.assertIsNone(sink.error)

    def test_decoder_feed_stops_after_revocation_during_partial_pipe_write(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        cancel = threading.Event()
        sink = self.sink(route_cancel=cancel)
        sink.started = True
        sink.write(frame)
        sink.write(frame)
        sink.draining.set()

        def partial_write(data):
            cancel.set()
            return 1

        process = mock.Mock()
        process.stdin.write.side_effect = partial_write
        process.poll.return_value = 0
        sink.process = process
        self.addCleanup(sink.close)
        sink._feed()
        process.stdin.write.assert_called_once()
        self.assertEqual(bytes(process.stdin.write.call_args.args[0]), frame)
        process.stdin.close.assert_not_called()
        self.assertFalse(sink.feed_done.is_set())
        self.assertEqual(sink.encoded_queued_bytes, len(frame))

    def test_packet_pts_stays_paired_with_encoded_record_through_decoder_feed(self):
        frame = bytes.fromhex('0b7700000040f1') + bytes(121)
        sink = self.sink()
        sink.started = True
        sink.write_packet(frame * 2, route_epoch=9, generation=1, pts=100,
                          dts=90, time_base_num=1, time_base_den=90_000)
        sink.write(frame)
        sink.write_packet(frame, route_epoch=9, generation=1, pts=500,
                          dts=490, time_base_num=1, time_base_den=90_000)
        queued = [sink.encoded.get_nowait() for _ in range(3)]
        self.assertEqual(
            [(data, None if timing is None else (
                timing.route_epoch, timing.generation, timing.pts, timing.dts,
                timing.time_base_num, timing.time_base_den,
                timing.packet_frame_count)) for data, timing in queued],
            [(frame * 2, (9, 1, 100, 90, 1, 90_000, 2)),
             (frame, None),
             (frame, (9, 1, 500, 490, 1, 90_000, 1))],
        )
        for item in queued:
            sink.encoded.put_nowait(item)

        class Stdin:
            def __init__(self):
                self.writes = []
                self.closed = False

            def write(self, data):
                self.writes.append(bytes(data))
                return len(data)

            def close(self):
                self.closed = True

        process = type('Process', (), {
            'stdin': Stdin(), 'stdout': mock.Mock(),
            'poll': lambda self: 0, 'wait': lambda self, timeout=None: 0,
        })()
        sink.process = process
        sink.draining.set()
        try:
            sink._feed()

            self.assertTrue(sink.feed_done.is_set())
            self.assertTrue(process.stdin.closed)
            self.assertEqual(process.stdin.writes, [frame * 2, frame, frame])
        finally:
            sink.close()


if __name__ == '__main__':
    unittest.main()