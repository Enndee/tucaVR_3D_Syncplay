from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import patch

from pcm_stream import PCMStreamError, PCMTeardownError, stream_pcm
from pcm_worker_sink import PCMWorkerSink
from state_audio_worker import PlaybackIntent, SinkStartResult
from server import State


class ConsumerFailureTest(unittest.TestCase):
    def test_start_ack_precedes_progress_and_clean_drained_eof(self):
        entered, release = threading.Event(), threading.Event()
        events = []

        def decode(path, stream, position, cancel, consume):
            entered.set()
            release.wait(1)
            consume(b'pcm')

        sink = PCMWorkerSink(lambda intent: 'fixture', lambda intent, block: events.append(('progress', block)),
                             lambda intent, error: events.append(('eof', error)), decode=decode,
                             reports_progress=True)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        try:
            result = sink.play(intent)
            self.assertEqual(result, SinkStartResult(True))
            self.assertTrue(entered.wait(1))
            self.assertEqual(events, [])
            release.set()
            deadline = time.monotonic() + 1
            while len(events) < 2 and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(events, [('progress', b'pcm'), ('eof', None)])
        finally:
            release.set()
            sink.close()

    def test_start_timeout_returns_bounded_rejection_and_cancels_consumer(self):
        threads = []

        def decode(path, stream, position, cancel, consume):
            return None

        sink = PCMWorkerSink(lambda intent: 'fixture', None, lambda intent, error: None,
                             decode=decode, startup_timeout=.02)
        intent = SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0)
        start = threading.Thread.start

        def defer_start(thread):
            threads.append(thread)

        try:
            with patch.object(threading.Thread, 'start', new=defer_start):
                result = sink.play(intent)
            self.assertEqual(result, SinkStartResult(False, 'audio_unavailable'))
            self.assertEqual(len(threads), 1)
            self.assertTrue(intent.cancel.is_set())
        finally:
            if threads:
                start(threads[0])
                sink.close()

    def test_stalled_decoder_is_reaped_without_delivering_samples(self):
        launch = subprocess.Popen
        processes, blocks = [], []

        def launch_stalled_decoder(command, **kwargs):
            process = launch([sys.executable, '-c', 'import time; time.sleep(20)'], **kwargs)
            processes.append(process)
            return process

        with patch('pcm_stream.shutil.which', return_value='fake-decoder'), \
                patch('pcm_stream.subprocess.Popen', side_effect=launch_stalled_decoder):
            with self.assertRaisesRegex(PCMStreamError, 'decoder stalled'):
                stream_pcm('unused', 0, 0, threading.Event(), blocks.append, idle_timeout=.1)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertTrue(processes[0].stdout.closed)
        self.assertEqual(blocks, [])

    def test_only_unresolved_decoder_cleanup_blocks_replacement(self):
        for failure, expected in ((PCMStreamError, 'audio_unavailable'),
                                  (PCMTeardownError, 'audio_teardown_unresolved')):
            with self.subTest(failure=failure):
                ended = threading.Event()
                errors = []

                def decode(*args):
                    raise failure('private decoder detail')

                def on_end(intent, error):
                    errors.append(error)
                    ended.set()

                sink = PCMWorkerSink(lambda intent: 'unused', None, on_end, decode=decode)
                sink.play(SimpleNamespace(cancel=threading.Event(), stream_index=0, position=0))
                try:
                    self.assertTrue(ended.wait(1))
                    self.assertEqual(errors, [expected])
                finally:
                    if failure is PCMTeardownError:
                        with self.assertRaisesRegex(RuntimeError, 'teardown unresolved'):
                            sink.close()
                    else:
                        sink.close()


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
class PCMStreamTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'marker.wav'
        with wave.open(str(self.path), 'wb') as output:
            output.setparams((2, 2, 48000, 0, 'NONE', 'not compressed'))
            output.writeframes(struct.pack('<hh', 0, 0) * 24000
                               + struct.pack('<hh', 1000, -1000) * 48000)

    def test_seek_streams_remaining_frames_through_eof(self):
        blocks = []
        frames = stream_pcm(self.path, 0, .5, threading.Event(), blocks.append)
        self.assertEqual(frames, 48000)
        self.assertGreater(len(blocks), 4)
        self.assertEqual(b''.join(blocks), struct.pack('<hh', 1000, -1000) * frames)

    def test_prepared_decoder_delivers_only_after_release(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                cancel, release, prepared = (threading.Event() for _ in range(3))
                blocks, frames, errors = [], [], []

                def decode():
                    try:
                        frames.append(stream_pcm(self.path, 0, .5, cancel, blocks.append,
                                                 release=release, prepared=prepared))
                    except Exception as exc:
                        errors.append(exc)

                worker = threading.Thread(target=decode, daemon=True)
                worker.start()
                try:
                    self.assertTrue(prepared.wait(3))
                    self.assertEqual(blocks, [])
                    (cancel if cancelled else release).set()
                    worker.join(3)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(errors, [])
                    count = 0 if cancelled else 48000
                    self.assertEqual(frames, [count])
                    self.assertEqual(b''.join(blocks), struct.pack('<hh', 1000, -1000) * count)
                finally:
                    cancel.set()
                    worker.join(3)

    def test_unreleased_preparation_times_out_without_delivering_pcm(self):
        blocks, prepared = [], threading.Event()
        with self.assertRaisesRegex(PCMStreamError, 'PCM release timed out'):
            stream_pcm(self.path, 0, 0, threading.Event(), blocks.append,
                       release=threading.Event(), prepared=prepared, release_timeout=.05)
        self.assertTrue(prepared.is_set())
        self.assertEqual(blocks, [])

    def test_release_offset_discards_whole_blocks_and_partial_block(self):
        release = threading.Event()
        release.set()
        blocks = []
        frames = stream_pcm(self.path, 0, .375, threading.Event(), blocks.append,
                            release=release, release_skip=lambda: 6000)
        self.assertEqual(frames, 48000)
        self.assertEqual(b''.join(blocks), struct.pack('<hh', 1000, -1000) * frames)

    def test_consumer_cancel_discards_buffered_blocks(self):
        cancel = threading.Event()
        blocks = []

        def consume(block):
            blocks.append(block)
            cancel.set()

        frames = stream_pcm(self.path, 0, 0, cancel, consume)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(frames, len(blocks[0]) // 4)
        self.assertEqual(stream_pcm(self.path, 0, 0, cancel, consume), 0)
        self.assertEqual(len(blocks), 1)

    def test_invalid_stream_reports_failure_without_delivering_pcm(self):
        blocks = []
        with self.assertRaises(PCMStreamError):
            stream_pcm(self.path, 9, 0, threading.Event(), blocks.append)
        self.assertEqual(blocks, [])

    @unittest.skipUnless(shutil.which('ffprobe'), 'FFprobe required')
    def test_worker_seek_replaces_decoder_and_delivers_new_position(self):
        root = self.path.parent
        state = State([root], b'x' * 32)
        first, second, ended = (threading.Event() for _ in range(3))
        received = []

        def consume(intent, block):
            received.append((intent.position, block))
            if intent.position == 0:
                first.set()
                if not intent.cancel.wait(3):
                    raise TimeoutError('seek did not cancel old decoder')
            else:
                second.set()

        def on_end(intent, error):
            state._report_audio_exit(intent, error)
            ended.set()

        state._install_test_audio_worker(lambda: PCMWorkerSink(state._resolve_audio_intent, consume, on_end))
        try:
            media = state.library.entry(root, self.path)['id']
            selected = state.update({'media_id': media})
            state.audio_tracks(dict(media_id=media, media_generation=selected['media_generation'],
                                    expected_revision=selected['revision'], stream_index=0))
            state.update({'playing': True})
            self.assertTrue(first.wait(2))
            newer = state.update({'position': .5})
            self.assertTrue(second.wait(2))
            self.assertTrue(ended.wait(2))
            self.assertEqual(received[0][0], 0)
            self.assertFalse(any(received[0][1]))
            self.assertTrue(all(position == .5 for position, _ in received[1:]))
            self.assertEqual(b''.join(block for _, block in received[1:]),
                             struct.pack('<hh', 1000, -1000) * 48000)
            self.assertFalse(state.snapshot()['playing'])
            self.assertIsNone(state.snapshot()['audio_error'])
            self.assertEqual(state.snapshot()['revision'], newer['revision'] + 1)
        finally:
            self.assertTrue(state.close())