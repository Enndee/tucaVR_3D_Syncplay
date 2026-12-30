import contextlib
import io
import struct
import unittest
import wave
from unittest.mock import Mock

from default_output_diagnostic import main
from pcm_stream import PCMStreamError


class DiagnosticTest(unittest.TestCase):
    def test_left_right_sequence_has_one_active_channel_at_a_time(self):
        def play(path, index, position, cancel, **options):
            with wave.open(str(path), 'rb') as tone:
                self.assertEqual((tone.getnchannels(), tone.getframerate(), tone.getnframes()), (2, 48000, 60000))
                frames = list(struct.iter_unpack('<hh', tone.readframes(60000)))
            left, gap, right = frames[:24000], frames[24000:36000], frames[36000:]
            self.assertTrue(any(l for l, _ in left))
            self.assertFalse(any(r for _, r in left))
            self.assertTrue(all(frame == (0, 0) for frame in gap))
            self.assertFalse(any(l for l, _ in right))
            self.assertTrue(any(r for _, r in right))
            self.assertLessEqual(max(abs(x) for frame in frames for x in frame), 512)
            options['on_prepared']()
            options['on_progress']()

        with contextlib.redirect_stdout(io.StringIO()):
            main(['--confirm-audible', '--left-right'], play=play)

    def test_requires_confirmation_before_invoking_playback(self):
        play = Mock()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            main([], play=play)
        self.assertEqual(error.exception.code, 2)
        play.assert_not_called()

    def test_confirmed_diagnostic_uses_only_bounded_generated_tone(self):
        def play(path, index, position, cancel, **options):
            self.assertEqual((index, position), (0, 0))
            self.assertTrue(options['_diagnostic_audible'])
            self.assertFalse(options['silent_release'].is_set())
            with wave.open(str(path), 'rb') as tone:
                self.assertEqual((tone.getnchannels(), tone.getsampwidth(), tone.getframerate(), tone.getnframes()),
                                 (1, 2, 48000, 24000))
                samples = struct.unpack('<24000h', tone.readframes(24000))
                self.assertEqual((samples[0], samples[-1]), (0, 0))
                self.assertGreater(max(samples), 0)
                self.assertLessEqual(max(map(abs, samples)), 512)
            options['on_prepared']()
            self.assertTrue(options['silent_release'].is_set())
            options['on_progress']()

        with contextlib.redirect_stdout(io.StringIO()) as output:
            main(['--confirm-audible'], play=play)
        self.assertIn('Confirm the tone was heard', output.getvalue())

    def test_no_delivery_is_not_success(self):
        with self.assertRaisesRegex(PCMStreamError, 'without delivery'):
            main(['--confirm-audible'], play=Mock())