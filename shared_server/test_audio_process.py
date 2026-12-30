import ctypes as C
import os
import shutil
from ctypes import wintypes as W
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave

from audio_process import _release_offset, isolated_worker_sink, play_isolated
from pcm_stream import PCMStreamError, PCMTeardownError
from server import State
from test_default_pcm_output import FakeAudio


class _RecordedOutput(FakeAudio):
    def __init__(self, trace):
        super().__init__()
        self.trace = trace

    def RawOutputStream(self, **kwargs):
        self.event('open')
        return self

    def event(self, name):
        with self.trace.open('a', encoding='ascii') as output:
            output.write(name + '\n')
        super().event(name)


def _ok(path, index, position, cancel, progress):
    Path(path).touch()
    progress(b'')


def _stuck(path, index, position, cancel, progress):
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])
    Path(path).write_text(str(child.pid), encoding='ascii')
    time.sleep(20)


def _exit_without_result(path, index, position, cancel, progress):
    os._exit(0)


def _progress_then_fail(path, index, position, cancel, progress):
    progress(b'initial progress')
    raise PCMStreamError('simulated decoder failure')


def _teardown_failure(path, index, position, cancel, progress):
    raise PCMTeardownError('simulated teardown failure')


def _worker_play(path, index, position, cancel, progress):
    path = Path(path)
    if position == 0:
        _stuck(path.with_suffix('.pid'), index, position, cancel, progress)
    else:
        # The parent holds a handle to the old descendant throughout this test.
        k = C.WinDLL('kernel32', use_last_error=True)
        k.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
        k.OpenProcess.restype = W.HANDLE
        k.WaitForSingleObject.argtypes = (W.HANDLE, W.DWORD)
        k.WaitForSingleObject.restype = W.DWORD
        k.CloseHandle.argtypes = (W.HANDLE,)
        child = k.OpenProcess(0x100000, False, int(path.with_suffix('.pid').read_text()))
        if not child:
            raise RuntimeError('cannot inspect old descendant')
        try:
            if k.WaitForSingleObject(child, 0) != 0:
                raise RuntimeError('old descendant still running')
        finally:
            k.CloseHandle(child)
        path.with_suffix('.done').write_text(f'{index}:{position}', encoding='ascii')


def _gated_progress(path, index, position, cancel, progress):
    path = Path(path)
    path.with_suffix('.started').touch()
    deadline = time.monotonic() + 4
    while not cancel.is_set() and time.monotonic() < deadline:
        if path.with_suffix('.release').exists():
            progress(b'fake block')
            while not cancel.is_set() and time.monotonic() < deadline:
                time.sleep(.01)
            return
        time.sleep(.01)


@unittest.skipUnless(sys.platform == 'win32', 'Windows job objects required')
class AudioProcessTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_supervised_prearmed_output_release_or_cancel(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / 'fixture.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 800)
            for abort in (False, True, 'during_release'):
                with self.subTest(abort=abort):
                    trace = root / f'{abort}.txt'
                    cancel = threading.Event()

                    class CancellingRelease(threading.Event):
                        @property
                        def monotonic_deadline(self):
                            cancel.set()
                            return 0

                    release = CancellingRelease() if abort == 'during_release' else threading.Event()

                    def prepared():
                        self.assertEqual(trace.read_text().splitlines(), ['open'])
                        (cancel if abort is True else release).set()

                    play_isolated(movie, 0, 0, cancel, silent_release=release, on_prepared=prepared,
                                  grace=.5, _test_output=_RecordedOutput(trace))
                    events = trace.read_text().splitlines()
                    self.assertTrue((cancel if abort else release).is_set())
                    if abort:
                        self.assertEqual(events, ['open', 'close'])
                    else:
                        self.assertEqual(events[:2], ['open', 'start'])
                        self.assertIn('write', events[2:-2])
                        self.assertEqual(events[-2:], ['drain', 'close'])

    def test_release_offset_includes_child_wakeup_and_rejects_missed_window(self):
        self.assertEqual(_release_offset(3000, 100, 100.125), 6000)
        self.assertEqual(_release_offset(3000, 0, 100.125), 3000)
        with self.assertRaisesRegex(PCMStreamError, 'outside timing window'):
            _release_offset(3000, 100, 100.375)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_silent_release_offset_crosses_process_boundary(self):
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / 'short.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 800)
            release = threading.Event()
            release.skip_frames = 6000
            with self.assertRaisesRegex(PCMStreamError, 'audio helper failed'):
                play_isolated(movie, 0, 0, threading.Event(), silent_release=release,
                              on_prepared=release.set, on_progress=lambda: self.fail('unexpected PCM delivery'))
            self.assertTrue(release.is_set(), 'decoder never reached the release gate')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_child_rejects_expired_deadline_before_any_delivery(self):
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / 'fixture.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 8000)
            release = threading.Event()
            delivered = []

            def prepared():
                release.monotonic_deadline = time.monotonic() - .3
                release.set()

            with self.assertRaisesRegex(PCMStreamError, 'audio helper failed'):
                play_isolated(movie, 0, 0, threading.Event(), silent_release=release,
                              on_prepared=prepared, on_progress=lambda: delivered.append(True))
            self.assertTrue(release.is_set())
            self.assertEqual(delivered, [])

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_silent_helper_prepares_without_delivery_then_releases_or_cancels(self):
        with tempfile.TemporaryDirectory() as folder:
            movie = Path(folder) / 'fixture.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 8000)
            for abort in (False, True):
                with self.subTest(abort=abort):
                    cancel, release, ready = (threading.Event() for _ in range(3))
                    events, errors = [], []

                    def prepared():
                        events.append('prepared')
                        ready.set()

                    def run():
                        try:
                            play_isolated(movie, 0, 0, cancel, silent_release=release,
                                          on_prepared=prepared, on_progress=lambda: events.append('progress'))
                        except Exception as exc:
                            errors.append(exc)

                    thread = threading.Thread(target=run, daemon=True)
                    thread.start()
                    try:
                        self.assertTrue(ready.wait(4))
                        self.assertEqual(events, ['prepared'])
                        (cancel if abort else release).set()
                        thread.join(4)
                        self.assertFalse(thread.is_alive())
                        self.assertEqual(errors, [])
                        self.assertEqual(events, ['prepared'] if abort else ['prepared', 'progress'])
                    finally:
                        cancel.set()
                        thread.join(4)

    @unittest.skipUnless(shutil.which('ffprobe') and shutil.which('ffmpeg'), 'FFmpeg tools required')
    def test_silent_probe_runs_real_decoder_inside_job(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / 'movie.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 8000)
            state = State([root], b'x' * 32)
            ended = threading.Event()
            progress, results = [], []
            report_progress, report_exit = state._report_audio_progress, state._report_audio_exit

            def on_progress(intent):
                progress.append(report_progress(intent))

            def on_exit(intent, error):
                results.append((error, report_exit(intent, error)))
                ended.set()

            state._report_audio_progress, state._report_audio_exit = on_progress, on_exit
            state._install_silent_pcm_probe()
            try:
                media = state.library.entry(root, movie)['id']
                selected = state.update({'media_id': media})
                state.audio_tracks(dict(media_id=media, media_generation=selected['media_generation'],
                                        expected_revision=selected['revision'], stream_index=0))
                state.update({'playing': True})
                self.assertTrue(ended.wait(5))
                self.assertEqual(progress, [True])
                self.assertEqual(results, [(None, True)])
                snapshot = state.snapshot()
                self.assertFalse(snapshot['playing'])
                self.assertFalse(snapshot['audio_enabled'])
                self.assertFalse(snapshot['reference_clock_valid'])
            finally:
                state.close()
                self.assertTrue(state._audio_worker.join(2))

    @unittest.skipUnless(shutil.which('ffprobe'), 'FFprobe required')
    def test_session_reports_running_only_after_current_helper_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / 'movie.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 8000)
            state = State([root], b'x' * 32)
            progressed = threading.Event()
            observed = []

            def on_progress(intent):
                observed.append((intent, state._report_audio_progress(intent)))
                progressed.set()

            state._install_test_audio_worker(lambda: isolated_worker_sink(
                state._resolve_audio_intent, state._report_audio_exit,
                progressed=on_progress, _run=_gated_progress))
            try:
                media = state.library.entry(root, movie)['id']
                selected = state.update({'media_id': media})
                state.audio_tracks(dict(media_id=media, media_generation=selected['media_generation'],
                                        expected_revision=selected['revision'], stream_index=0))
                state.update({'playing': True})
                deadline = time.monotonic() + 3
                while not movie.with_suffix('.started').exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue(movie.with_suffix('.started').exists())
                self.assertFalse(state.snapshot()['audio_process_running'])
                movie.with_suffix('.release').touch()
                self.assertTrue(progressed.wait(2))
                self.assertTrue(observed[0][1])
                self.assertTrue(state.snapshot()['audio_process_running'])
                self.assertFalse(state.snapshot()['reference_clock_valid'])
                paused = state.update({'playing': False})
                self.assertFalse(state._report_audio_progress(observed[0][0]))
                self.assertFalse(state.snapshot()['audio_process_running'])
                self.assertEqual(state.snapshot()['revision'], paused['revision'])
            finally:
                state.close()
                self.assertTrue(state._audio_worker.join(2))

    @unittest.skipUnless(shutil.which('ffprobe'), 'FFprobe required')
    def test_session_seek_waits_for_previous_process_tree(self):
        k = C.WinDLL('kernel32', use_last_error=True)
        k.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
        k.OpenProcess.restype = W.HANDLE
        k.CloseHandle.argtypes = (W.HANDLE,)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            movie = root / 'movie.wav'
            with wave.open(str(movie), 'wb') as output:
                output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                output.writeframes(b'\0\0' * 8000)
            state = State([root], b'x' * 32)
            ended = threading.Event()
            results = []
            handle = None

            def on_end(intent, error):
                results.append((intent.position, error, state._report_audio_exit(intent, error)))
                ended.set()

            state._install_test_audio_worker(lambda: isolated_worker_sink(
                state._resolve_audio_intent, on_end, _run=_worker_play, grace=.05))
            try:
                media = state.library.entry(root, movie)['id']
                selected = state.update({'media_id': media})
                state.audio_tracks(dict(media_id=media, media_generation=selected['media_generation'],
                                        expected_revision=selected['revision'], stream_index=0))
                state.update({'playing': True})
                deadline = time.monotonic() + 4
                marker = movie.with_suffix('.pid')
                while time.monotonic() < deadline:
                    value = marker.read_text(encoding='ascii') if marker.exists() else ''
                    if value.isdecimal():
                        handle = k.OpenProcess(0x100000, False, int(value))
                        break
                    time.sleep(.01)
                self.assertTrue(handle, 'old helper did not start its descendant')
                seek = state.update({'position': .5})
                self.assertTrue(ended.wait(5), 'replacement helper did not report completion')
                self.assertEqual(results, [(.5, None, True)])
                self.assertEqual(movie.with_suffix('.done').read_text(encoding='ascii'), '0:0.5')
                self.assertEqual(state.snapshot()['revision'], seek['revision'] + 1)
                self.assertFalse(state.snapshot()['playing'])
            finally:
                if handle:
                    k.CloseHandle(handle)
                self.assertTrue(state.close())
    def test_exit_zero_without_completion_is_not_success(self):
        with self.assertRaisesRegex(PCMStreamError, 'audio helper failed'):
            play_isolated('unused', 0, 0, threading.Event(), _run=_exit_without_result)
    def test_clean_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'ran'
            play_isolated(marker, 0, 0, threading.Event(), _run=_ok)
            self.assertTrue(marker.exists())

    def test_progress_does_not_mask_later_child_failure(self):
        progress = []
        with self.assertRaisesRegex(PCMStreamError, 'audio helper failed'):
            play_isolated('unused', 0, 0, threading.Event(), _run=_progress_then_fail,
                          on_progress=lambda: progress.append(True))
        self.assertEqual(progress, [True])

    def test_child_teardown_failure_keeps_distinct_parent_category(self):
        with self.assertRaisesRegex(PCMTeardownError, 'unresolved teardown'):
            play_isolated('unused', 0, 0, threading.Event(), _run=_teardown_failure)

    def test_cancel_reaps_uncooperative_helper_and_descendant(self):
        k = C.WinDLL('kernel32', use_last_error=True)
        k.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
        k.OpenProcess.restype = W.HANDLE
        k.WaitForSingleObject.argtypes = (W.HANDLE, W.DWORD)
        k.WaitForSingleObject.restype = W.DWORD
        k.CloseHandle.argtypes = (W.HANDLE,)
        k.CloseHandle.restype = W.BOOL
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'pid'
            cancel = threading.Event()
            handles, errors = [], []

            def observe():
                deadline = time.monotonic() + 4
                try:
                    while time.monotonic() < deadline:
                        value = marker.read_text(encoding='ascii') if marker.exists() else ''
                        if value.isdecimal():
                            handles.append(k.OpenProcess(0x100000, False, int(value)))
                            return
                        time.sleep(.01)
                    errors.append('descendant did not start')
                finally:
                    cancel.set()

            watcher = threading.Thread(target=observe)
            watcher.start()
            try:
                play_isolated(marker, 0, 0, cancel, grace=.05, _run=_stuck)
                self.assertFalse(errors)
                self.assertTrue(handles and handles[0])
                self.assertEqual(k.WaitForSingleObject(handles[0], 0), 0)
            finally:
                watcher.join(5)
                if handles and handles[0]:
                    k.CloseHandle(handles[0])

    def test_stall_fails_instead_of_reporting_eof(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / 'pid'
            with self.assertRaisesRegex(PCMStreamError, 'audio helper stalled'):
                play_isolated(marker, 0, 0, threading.Event(), stall_timeout=2, _run=_stuck)
            self.assertTrue(marker.is_file(), 'helper never reached the simulated driver stall')