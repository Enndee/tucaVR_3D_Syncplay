"""Source guard only; JVM tests exercise the boolean validator itself."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SharedAudioSessionContract(unittest.TestCase):
    def test_session_parser_uses_strict_audio_and_clock_values(self):
        source = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf-8')
        self.assertIn('sessionBoolean(json.has("audio_enabled"), json.opt("audio_enabled"), false)', source)
        self.assertIn('sessionBoolean(json.has("reference_clock_valid"), json.opt("reference_clock_valid"), !audioEnabled)', source)
        self.assertIn('require(value is Boolean)', source)
        self.assertNotIn('json.optBoolean("audio_enabled"', source)
        self.assertNotIn('json.optBoolean("reference_clock_valid"', source)


if __name__ == '__main__':
    unittest.main()