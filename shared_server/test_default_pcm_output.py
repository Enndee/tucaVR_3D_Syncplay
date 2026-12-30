from pathlib import Path
import shutil
import tempfile
import threading
import unittest
import wave
from types import SimpleNamespace

from default_pcm_output import play_default_pcm
from pcm_worker_sink import PCMWorkerSink
from pcm_stream import PCMStreamError, PCMTeardownError
from state_audio_worker import SinkStartResult


class FakeAudio:
    @staticmethod
    def WasapiSettings(**kwargs):
        return kwargs

    def __init__(self):
        self.default = 3
        self.calls = []
        self.fail = set()

    def query_hostapis(self):
        return [{'name': 'Other', 'default_output_device': 1, 'devices': [1]},
                {'name': 'Windows WASAPI', 'default_output_device': self.default, 'devices': [3, 4]}]

    def query_devices(self, index):
        return {'name': f'Output {index}', 'max_output_channels': 2}

    def check_output_settings(self, **kwargs):
        self.calls.append(('check', kwargs))

    def RawOutputStream(self, **kwargs):
        self.calls.append(('open', kwargs))
        return self

    def event(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise OSError('driver error')

    def start(self):
        self.event('start')

    def write(self, block):
        self.event('write')
        return False

    def stop(self, *, ignore_errors):
        assert not ignore_errors
        self.event('drain')

    def abort(self, *, ignore_errors):
        assert not ignore_errors
        self.event('abort')

    def close(self, *, ignore_errors):
        assert not ignore_errors
        self.event('close')


class DefaultOutputTest(unittest.TestCase):
    def test_pcm_worker_clean_eof_is_published_only_after_fake_output_drain(self):
        sd = FakeAudio()
        entered, release, ended = threading.Event(), threading.Event(), threading.Event()
        events = []

        def decode_output(path, index, position, cancel, write):
            write(b'pcm-block')
            return 1

        def decode(path, index, position, cancel, consume):
            entered.set()
            if not release.wait(1):
                raise TimeoutError('test did not release decoder')
            return play_default_pcm(path, index, position, cancel, consume, sd=sd,
                                    decode=decode_output)

        def on_end(intent, error):
            events.append(('end', error))
            ended.set()

        sink = PCMWorkerSink(lambda intent: 'fixture',
                             lambda intent, block: events.append(('progress', block)),
                             on_end, decode=decode, startup_timeout=.5)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            result = sink.play(intent)
            self.assertEqual(result, SinkStartResult(True))
            self.assertTrue(entered.wait(1))
            self.assertEqual(events, [])
            release.set()
            self.assertTrue(ended.wait(1))
            self.assertEqual(sd.calls[2:], ['start', 'write', 'drain', 'close'])
            self.assertEqual(events, [('progress', b'pcm-block'), ('end', None)])
        finally:
            release.set()
            sink.close()

    def test_pcm_worker_drain_failure_is_bounded_error_not_clean_eof(self):
        sd = FakeAudio()
        sd.fail.add('drain')
        events, ended = [], threading.Event()

        def decode_output(path, index, position, cancel, write):
            return 1

        def decode(path, index, position, cancel, consume):
            return play_default_pcm(path, index, position, cancel, consume,
                                    sd=sd, decode=decode_output)

        def on_end(intent, error):
            events.append(error)
            ended.set()

        sink = PCMWorkerSink(lambda intent: 'fixture', lambda intent, block: None,
                             on_end, decode=decode)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            self.assertEqual(sink.play(intent), SinkStartResult(True))
            self.assertTrue(ended.wait(1))
            self.assertEqual(events, ['audio_unavailable'])
            self.assertEqual(sd.calls[2:], ['start', 'drain', 'abort', 'close'])
        finally:
            sink.close()

    def test_cancel_during_output_drain_suppresses_stale_terminal_event(self):
        sd = FakeAudio()
        draining, release_drain, ended = threading.Event(), threading.Event(), threading.Event()
        events = []

        def blocked_drain(*, ignore_errors):
            assert not ignore_errors
            sd.calls.append('drain')
            draining.set()
            if not release_drain.wait(1):
                raise TimeoutError('test did not release output drain')

        sd.stop = blocked_drain

        def decode_output(path, index, position, cancel, write):
            write(b'pcm-block')
            return 1

        def decode(path, index, position, cancel, consume):
            return play_default_pcm(path, index, position, cancel, consume,
                                    sd=sd, decode=decode_output)

        def on_end(intent, error):
            events.append(error)
            ended.set()

        sink = PCMWorkerSink(lambda intent: 'fixture', lambda intent, block: None,
                             on_end, decode=decode)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            self.assertEqual(sink.play(intent), SinkStartResult(True))
            self.assertTrue(draining.wait(1))
            intent.cancel.set()
            release_drain.set()
            sink._thread.join(1)
            self.assertFalse(sink._thread.is_alive())
            self.assertFalse(ended.is_set())
            self.assertEqual(events, [])
            self.assertEqual(sd.calls[2:], ['start', 'write', 'drain', 'close'])
        finally:
            release_drain.set()
            sink.close()

    def test_endpoint_loss_during_drain_is_not_reported_as_clean_eof(self):
        sd = FakeAudio()
        endpoint, replacement_seen = ['original'], threading.Event()

        def endpoint_identity():
            if endpoint[0] == 'replacement':
                replacement_seen.set()
            return endpoint[0]

        def blocked_drain(*, ignore_errors):
            assert not ignore_errors
            sd.calls.append('drain')
            endpoint[0] = 'replacement'
            self.assertTrue(replacement_seen.wait(1), 'endpoint monitor missed replacement')

        sd.stop = blocked_drain

        def decode(path, index, position, stop, write):
            write(b'pcm-block')
            return 1

        with self.assertRaisesRegex(PCMStreamError, 'default output changed'):
            play_default_pcm('movie', 0, 0, threading.Event(), lambda _: None,
                             sd=sd, decode=decode, endpoint_identity=endpoint_identity)
        self.assertEqual(sd.calls[2:], ['start', 'write', 'drain', 'close'])

    def test_endpoint_loss_during_close_invalidates_clean_eof(self):
        sd = FakeAudio()
        endpoint = ['original']
        monitor_entered, release_monitor, monitor_finished = (threading.Event() for _ in range(3))

        def endpoint_identity():
            if threading.current_thread().name == 'default-output-watch':
                monitor_entered.set()
                if not release_monitor.wait(1):
                    raise TimeoutError('test did not release endpoint monitor')
                value = endpoint[0]
                if value != 'original':
                    monitor_finished.set()
                return value
            return 'original'

        def close(*, ignore_errors):
            assert not ignore_errors
            sd.calls.append('close')
            endpoint[0] = 'replacement'
            release_monitor.set()
            if not monitor_finished.wait(1):
                raise TimeoutError('endpoint monitor did not observe replacement')

        sd.close = close

        def decode(path, index, position, stop, write):
            self.assertTrue(monitor_entered.wait(1), 'endpoint monitor did not start')
            write(b'pcm-block')
            return 1

        with self.assertRaisesRegex(PCMStreamError, 'default output changed'):
            play_default_pcm('movie', 0, 0, threading.Event(), lambda _: None,
                             sd=sd, decode=decode, endpoint_identity=endpoint_identity)
        self.assertEqual(sd.calls[2:], ['start', 'write', 'drain', 'close'])

    def test_stuck_endpoint_monitor_reports_unresolved_worker_teardown(self):
        sd = FakeAudio()
        monitor_entered, release_monitor, monitor_exited = (threading.Event() for _ in range(3))
        events, ended = [], threading.Event()

        def endpoint_identity():
            if threading.current_thread().name == 'default-output-watch':
                monitor_entered.set()
                try:
                    if not release_monitor.wait(1):
                        raise TimeoutError('test did not release endpoint monitor')
                finally:
                    monitor_exited.set()
            return 'original'

        def decode_output(path, index, position, cancel, write):
            self.assertTrue(monitor_entered.wait(1), 'endpoint monitor did not start')
            write(b'pcm-block')
            return 1

        def decode(path, index, position, cancel, consume):
            return play_default_pcm(path, index, position, cancel, consume,
                                    sd=sd, decode=decode_output,
                                    endpoint_identity=endpoint_identity)

        sink = PCMWorkerSink(lambda intent: 'fixture',
                             lambda intent, block: events.append(('progress', block)),
                             lambda intent, error: (events.append(('end', error)), ended.set()),
                             decode=decode)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            self.assertEqual(sink.play(intent), SinkStartResult(True))
            self.assertTrue(ended.wait(1))
            self.assertEqual(events, [('progress', b'pcm-block'),
                                      ('end', 'audio_teardown_unresolved')])
            self.assertEqual(sd.calls[2:], ['start', 'write', 'drain', 'close'])
            with self.assertRaisesRegex(RuntimeError, 'teardown unresolved'):
                sink.close()
        finally:
            release_monitor.set()
            sink._thread.join(1)
            self.assertTrue(monitor_exited.wait(1))

    def test_cancel_during_blocked_output_write_suppresses_progress(self):
        sd = FakeAudio()
        writing, release_write = threading.Event(), threading.Event()
        cancel, consumed = threading.Event(), []

        def blocked_write(block):
            sd.calls.append('write')
            writing.set()
            if not release_write.wait(1):
                raise TimeoutError('test did not release output write')
            return False

        sd.write = blocked_write

        def decode(path, index, position, stop, write):
            write(b'pcm-block')
            return 1

        def run():
            try:
                play_default_pcm('movie', 0, 0, cancel, consumed.append, sd=sd, decode=decode)
            except Exception as exc:
                consumed.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(writing.wait(1))
            cancel.set()
            release_write.set()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(consumed, [])
            self.assertEqual(sd.calls[2:], ['start', 'write', 'abort', 'close'])
        finally:
            release_write.set()
            thread.join(1)

    def test_output_underrun_is_error_and_never_reports_progress_or_clean_eof(self):
        sd = FakeAudio()
        sd.write = lambda block: (sd.calls.append('write') or True)
        events, ended = [], threading.Event()

        def decode_output(path, index, position, cancel, write):
            write(b'pcm-block')
            return 1

        def decode(path, index, position, cancel, consume):
            return play_default_pcm(path, index, position, cancel, consume,
                                    sd=sd, decode=decode_output)

        sink = PCMWorkerSink(lambda intent: 'fixture',
                             lambda intent, block: events.append(('progress', block)),
                             lambda intent, error: (events.append(('end', error)), ended.set()),
                             decode=decode)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            self.assertEqual(sink.play(intent), SinkStartResult(True))
            self.assertTrue(ended.wait(1))
            self.assertEqual(events, [('end', 'audio_unavailable')])
            self.assertEqual(sd.calls[2:], ['start', 'write', 'abort', 'close'])
        finally:
            sink.close()

    def test_abort_failure_overrides_output_error_and_quarantines_worker(self):
        sd = FakeAudio()
        sd.fail.add('abort')
        sd.write = lambda block: (sd.calls.append('write') or True)
        events, ended = [], threading.Event()

        def decode_output(path, index, position, cancel, write):
            write(b'pcm-block')
            return 1

        def decode(path, index, position, cancel, consume):
            return play_default_pcm(path, index, position, cancel, consume,
                                    sd=sd, decode=decode_output)

        sink = PCMWorkerSink(lambda intent: 'fixture',
                             lambda intent, block: events.append(('progress', block)),
                             lambda intent, error: (events.append(('end', error)), ended.set()),
                             decode=decode)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            self.assertEqual(sink.play(intent), SinkStartResult(True))
            self.assertTrue(ended.wait(1))
            self.assertEqual(events, [('end', 'audio_teardown_unresolved')])
            self.assertEqual(sd.calls[2:], ['start', 'write', 'abort', 'close'])
            with self.assertRaisesRegex(RuntimeError, 'teardown unresolved'):
                sink.close()
        finally:
            if sink._thread.is_alive():
                sink.close()

    def test_partial_output_start_failure_aborts_closes_and_reports_error(self):
        sd = FakeAudio()
        sd.fail.add('start')
        events, ended = [], threading.Event()

        def decode_output(path, index, position, cancel, write):
            return 1

        def decode(path, index, position, cancel, consume):
            return play_default_pcm(path, index, position, cancel, consume,
                                    sd=sd, decode=decode_output)

        sink = PCMWorkerSink(lambda intent: 'fixture',
                             lambda intent, block: events.append(('progress', block)),
                             lambda intent, error: (events.append(('end', error)), ended.set()),
                             decode=decode)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            self.assertEqual(sink.play(intent), SinkStartResult(True))
            self.assertTrue(ended.wait(1))
            self.assertEqual(events, [('end', 'audio_unavailable')])
            self.assertEqual(sd.calls[2:], ['start', 'abort', 'close'])
        finally:
            sink.close()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_real_decoder_prepares_while_fake_output_is_stopped(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fixture.wav'
            with wave.open(str(path), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 800)
            sd = FakeAudio()
            release, ready, cancel = (threading.Event() for _ in range(3))
            results, errors = [], []

            def play():
                try:
                    results.append(play_default_pcm(path, 0, 0, cancel, lambda _: None,
                                                    sd=sd, release=release, prepared=ready))
                except Exception as exc:
                    errors.append(exc)

            thread = threading.Thread(target=play, daemon=True)
            thread.start()
            try:
                self.assertTrue(ready.wait(4))
                self.assertEqual([call[0] for call in sd.calls], ['check', 'open'])
                release.set()
                thread.join(4)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(results, [4800])
                self.assertEqual(sd.calls[2], 'start')
                self.assertIn('write', sd.calls)
                self.assertEqual(sd.calls[-2:], ['drain', 'close'])
            finally:
                cancel.set()
                thread.join(4)

    def test_prearmed_output_starts_only_after_release_and_rechecks_binding(self):
        for outcome in ('release', 'cancel', 'replacement'):
            with self.subTest(outcome=outcome):
                sd = FakeAudio()
                release, cancel = threading.Event(), threading.Event()
                bound = ['default']
                received = []

                def decode(path, index, position, stop, write, **options):
                    self.assertIs(options['release'], release)
                    self.assertEqual([call[0] for call in sd.calls], ['check', 'open'])
                    if outcome == 'cancel':
                        cancel.set()
                        return 0
                    if outcome == 'replacement':
                        bound[0] = 'replacement'
                    release.set()
                    write(b'\0' * 4)
                    return 1

                def run():
                    return play_default_pcm('movie', 2, 0, cancel, received.append,
                                            sd=sd, decode=decode, release=release,
                                            endpoint_identity=lambda: 'default',
                                            device_identity=lambda backend, index: bound[0])

                if outcome == 'replacement':
                    with self.assertRaisesRegex(PCMStreamError, 'identity mismatch'):
                        run()
                else:
                    self.assertEqual(run(), int(outcome == 'release'))
                expected = ['start', 'write', 'drain', 'close'] if outcome == 'release' else ['close']
                self.assertEqual(sd.calls[2:], expected)
                self.assertEqual(len(received), int(outcome == 'release'))

    def test_binding_changed_after_open_closes_without_starting(self):
        sd = FakeAudio()
        identities = iter(('actual-default', 'actual-default', 'replacement'))
        with self.assertRaisesRegex(PCMStreamError, 'identity mismatch'):
            play_default_pcm('movie', 2, 0, threading.Event(), self.fail, sd=sd,
                             endpoint_identity=lambda: 'actual-default',
                             device_identity=lambda backend, index: next(identities))
        self.assertEqual(sd.calls[2:], ['close'])

    def test_stale_index_never_opens_even_with_matching_display_name(self):
        sd = FakeAudio()
        with self.assertRaisesRegex(PCMStreamError, 'identity mismatch'):
            play_default_pcm('movie', 2, 0, threading.Event(), self.fail, sd=sd,
                             endpoint_identity=lambda: 'windows-default',
                             device_identity=lambda backend, index: 'stale-endpoint')
        self.assertEqual(sd.calls, [])

    def test_matching_identity_is_checked_again_before_open(self):
        sd = FakeAudio()
        identities = iter(('actual-default', 'replacement'))
        with self.assertRaisesRegex(PCMStreamError, 'identity mismatch'):
            play_default_pcm('movie', 2, 0, threading.Event(), self.fail, sd=sd,
                             endpoint_identity=lambda: 'actual-default',
                             device_identity=lambda backend, index: next(identities))
        self.assertEqual([call[0] for call in sd.calls], ['check'])

    def test_identity_change_interrupts_idle_decoder_even_with_cached_device_index(self):
        sd = FakeAudio()
        endpoint = ['original']

        def decode(path, index, position, stop, write):
            endpoint[0] = 'replacement'
            self.assertTrue(stop.wait(1), 'idle decoder was not cancelled')
            write(b'\0' * 4)
            return 0

        with self.assertRaisesRegex(PCMStreamError, 'default output changed'):
            play_default_pcm('movie', 2, 0, threading.Event(), self.fail, sd=sd,
                             decode=decode, endpoint_identity=lambda: endpoint[0])
        self.assertEqual(sd.calls[2:], ['start', 'abort', 'close'])

    def test_default_then_drain_before_return(self):
        sd = FakeAudio()
        blocks = []

        def decode(path, index, position, cancel, write):
            self.assertEqual((path, index, position), ('movie', 2, 5))
            write(b'\0' * 4)
            return 1

        self.assertEqual(play_default_pcm('movie', 2, 5, threading.Event(), blocks.append,
                                         sd=sd, decode=decode, endpoint_identity=lambda: 'default',
                                         device_identity=lambda backend, index: 'default' if index == 3 else None), 1)
        settings = dict(device=3, samplerate=48000, channels=2, dtype='int16',
                        extra_settings=dict(exclusive=False, auto_convert=True))
        self.assertEqual(sd.calls, [('check', settings), ('open', settings), 'start', 'write', 'drain', 'close'])
        self.assertEqual(blocks, [b'\0' * 4])

    def test_cancel_aborts_and_skips_later_samples(self):
        sd = FakeAudio()
        cancel = threading.Event()

        def decode(path, index, position, cancel, write):
            write(b'\0' * 4)
            cancel.set()
            write(b'\0' * 4)
            return 1

        play_default_pcm('movie', 2, 0, cancel, lambda _: None, sd=sd, decode=decode)
        self.assertEqual(sd.calls[2:], ['start', 'write', 'abort', 'close'])

    def test_reported_default_change_aborts_without_fallback(self):
        sd = FakeAudio()

        def decode(path, index, position, cancel, write):
            sd.default = 4
            write(b'\0' * 4)

        with self.assertRaisesRegex(PCMStreamError, 'default output changed'):
            play_default_pcm('movie', 2, 0, threading.Event(), None, sd=sd, decode=decode)
        self.assertEqual(sd.calls[2:], ['start', 'abort', 'close'])

    def test_missing_default_never_opens_a_stream(self):
        sd = FakeAudio()
        sd.default = -1
        with self.assertRaisesRegex(PCMStreamError, 'default output unavailable'):
            play_default_pcm('movie', 2, 0, threading.Event(), None, sd=sd, decode=None)
        self.assertEqual(sd.calls, [])

    def test_failed_drain_is_not_eof_and_failed_close_is_unresolved(self):
        for close_fails in (False, True):
            with self.subTest(close_fails=close_fails):
                sd = FakeAudio()
                sd.fail = {'drain', 'close'} if close_fails else {'drain'}
                error = PCMTeardownError if close_fails else PCMStreamError
                with self.assertRaisesRegex(error, 'teardown unresolved' if close_fails else 'default output failed'):
                    play_default_pcm('movie', 2, 0, threading.Event(), None, sd=sd, decode=lambda *args: 1)
                self.assertEqual(sd.calls[2:], ['start', 'drain', 'abort', 'close'])