from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from audio_streams import parse_audio_streams
from pcm_preview import decode_preview
from server import AudioUnavailable, State


class TrackSelectionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.movie = self.root / 'movie.mkv'
        self.movie.write_bytes(b'first')
        other = self.root / 'other.mkv'
        other.write_bytes(b'second')
        self.state = State([self.root], b'k' * 32)
        self.addCleanup(self.state.close)
        self.item = self.state.library.entry(self.root, self.movie)['id']
        self.other = self.state.library.entry(self.root, other)['id']
        self.state.update({'media_id': self.item})

    def selection(self, index):
        state = self.state.snapshot()
        return dict(media_id=state['media_id'], media_generation=state['media_generation'],
                    expected_revision=state['revision'], stream_index=index)

    def test_delayed_probe_cannot_select_after_movie_switch(self):
        entered, release = threading.Event(), threading.Event()
        errors = []
        selection = self.selection(2)

        def probe(path):
            entered.set()
            if not release.wait(3):
                raise AssertionError('probe gate timed out')
            return parse_audio_streams({'streams': [{'index': 2, 'codec_type': 'audio'}]})

        def select():
            try:
                self.state.audio_tracks(selection)
            except Exception as exc:
                errors.append(exc)

        with patch('server.probe_audio_streams', side_effect=probe):
            worker = threading.Thread(target=select, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                with self.assertRaisesRegex(AudioUnavailable, 'audio_probe_busy'):
                    self.state.audio_tracks()
                self.state.update({'media_id': self.other})
            finally:
                release.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual([str(exc) for exc in errors], ['stale_media'])
        self.assertEqual(self.state.snapshot()['media_id'], self.other)
        self.assertIsNone(self.state.snapshot()['selected_audio_stream'])

    def test_delayed_probe_cannot_select_replaced_source_same_media_generation(self):
        entered, release = threading.Event(), threading.Event()
        errors = []
        selection = self.selection(2)

        def probe(path):
            entered.set()
            if not release.wait(3):
                raise AssertionError('probe gate timed out')
            return parse_audio_streams({'streams': [{'index': 2, 'codec_type': 'audio'}]})

        def select():
            try:
                self.state.audio_tracks(selection)
            except Exception as exc:
                errors.append(exc)

        with patch('server.probe_audio_streams', side_effect=probe):
            worker = threading.Thread(target=select, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                before = self.movie.stat()
                self.movie.write_bytes(b'replaced while probe was blocked')
                self.assertNotEqual(self.state.library.file_signature(before),
                                    self.state.library.file_signature(self.movie.stat()))
            finally:
                release.set()
                worker.join(3)

        self.assertFalse(worker.is_alive())
        self.assertEqual([str(exc) for exc in errors], ['stale_media'])
        snapshot = self.state.snapshot()
        self.assertEqual(snapshot['media_id'], self.item)
        self.assertEqual(snapshot['media_generation'], selection['media_generation'])
        self.assertIsNone(snapshot['selected_audio_stream'])

    def test_source_revalidation_does_not_hold_state_lock(self):
        entered, release = threading.Event(), threading.Event()
        errors = []
        selection = self.selection(2)
        original_resolve = self.state.library.resolve
        calls = []

        def resolve(media_id):
            calls.append(media_id)
            if len(calls) == 2:
                entered.set()
                if not release.wait(3):
                    raise AssertionError('revalidation gate timed out')
            return original_resolve(media_id)

        def probe(path):
            return parse_audio_streams({'streams': [{'index': 2, 'codec_type': 'audio'}]})

        def select():
            try:
                self.state.audio_tracks(selection)
            except Exception as exc:
                errors.append(exc)

        with patch.object(self.state.library, 'resolve', side_effect=resolve), \
                patch('server.probe_audio_streams', side_effect=probe):
            worker = threading.Thread(target=select, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                updated = self.state.update({'playing': False})
                self.assertGreater(updated['revision'], selection['expected_revision'])
            finally:
                release.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual([str(exc) for exc in errors], ['revision_conflict'])
        self.assertIsNone(self.state.snapshot()['selected_audio_stream'])

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools required')
    def test_explicit_tracks_decode_distinct_tones_without_output_and_replacement_clears_selection(self):
        ffmpeg = shutil.which('ffmpeg')
        subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-y',
                        '-f', 'lavfi', '-i', 'color=size=32x32:duration=0.5',
                        '-f', 'lavfi', '-i', 'anullsrc=r=8000:cl=mono:d=0.5',
                        '-f', 'lavfi', '-i', 'sine=frequency=500:sample_rate=8000:duration=0.4',
                        '-filter_complex', '[2:a]adelay=100:all=1[delayed]',
                        '-f', 'lavfi', '-i', 'sine=frequency=1000:sample_rate=8000:duration=0.5',
                        '-map', '0:v', '-map', '1:a', '-map', '[delayed]', '-map', '3:a', '-c:v', 'ffv1',
                        '-c:a', 'pcm_s16le', str(self.movie)], check=True, timeout=15)
        tracks = self.state.audio_tracks()
        self.assertEqual([track['index'] for track in tracks['streams']], [1, 2, 3])
        with self.assertRaises(ValueError):
            self.state.audio_tracks(self.selection(0))
        selection = self.selection(3)
        selected = self.state.audio_tracks(selection)
        self.assertEqual(selected['selected_audio_stream'], 3)
        with self.assertRaisesRegex(RuntimeError, 'revision_conflict'):
            self.state.audio_tracks(selection)
        silence = decode_preview(self.movie, 1, position=.12, frames=2400)
        self.assertEqual(len(silence), 9600)
        self.assertFalse(any(silence))
        self.assertFalse(any(decode_preview(self.movie, 2, position=0, frames=2400)))

        def decoded_frequency(stream_index, position):
            frames = 9600  # 0.2 s, within the tone after stream 2's 100 ms delay
            pcm = decode_preview(self.movie, stream_index, position=position, frames=frames)
            self.assertEqual(len(pcm), frames * 4)
            samples = (struct.unpack_from('<h', pcm, offset)[0]
                       for offset in range(0, len(pcm), 4))
            previous = next(samples)
            crossings = 0
            for sample in samples:
                if (previous < 0 <= sample) or (sample < 0 <= previous):
                    crossings += 1
                previous = sample
            return crossings * 48000 / (2 * frames)

        self.assertAlmostEqual(decoded_frequency(2, .12), 500, delta=15)
        self.assertAlmostEqual(decoded_frequency(selected['selected_audio_stream'], 0), 1000, delta=15)
        with self.assertRaisesRegex(RuntimeError, 'preview decode failed'):
            decode_preview(self.movie, 0, frames=2400)
        self.movie.write_bytes(b'replacement under the same name')
        replaced = self.state.update({'media_id': self.item})
        self.assertGreater(replaced['media_generation'], selected['media_generation'])
        self.assertIsNone(replaced['selected_audio_stream'])
        self.assertFalse(replaced['audio_enabled'])