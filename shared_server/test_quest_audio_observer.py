import json
import tempfile
import unittest
from pathlib import Path

from quest_audio_observer import observer_token_from_config, observer_token_from_key


class QuestAudioObserverTests(unittest.TestCase):
    def test_key_derivation_is_stable_and_valid_hex(self):
        key = bytes(range(32))
        token = observer_token_from_key(key)
        self.assertEqual(len(token), 64)
        self.assertEqual(token, observer_token_from_key(key))
        self.assertNotEqual(token, observer_token_from_key(bytes([1]) * 32))

    def test_config_derivation_matches_gui_key(self):
        key = bytes(range(32))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "server.json"
            path.write_text(json.dumps({"key": key.hex(), "roots": []}), encoding="utf-8")
            self.assertEqual(observer_token_from_config(path), observer_token_from_key(key))

    def test_rejects_bad_config_keys(self):
        for value in ("invalid", "00" * 31, "00" * 33):
            with self.subTest(value=value[:12]), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "server.json"
                path.write_text(json.dumps({"key": value}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    observer_token_from_config(path)


if __name__ == "__main__":
    unittest.main()
