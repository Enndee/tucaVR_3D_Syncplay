"""Silent encoded capture handoff tests; no audio endpoints are opened."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from quest_audio_lab import SilentCapture
from quest_audio_lab_runner import LabError, capture_snapshot, save_capture


class CaptureHandoffTests(unittest.TestCase):
    def test_exact_snapshot_and_no_overwrite(self):
        capture = SilentCapture(64)
        capture.write(b'first')
        capture.write(b'second')
        data, info = capture_snapshot(capture)
        capture.write(b'later')
        self.assertEqual(info['packets'], 2)
        self.assertEqual(info['sha256'], hashlib.sha256(b'firstsecond').hexdigest())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'capture.ac3'
            save_capture(path, data, info)
            self.assertEqual(path.read_bytes(), b'firstsecond')
            with self.assertRaises(FileExistsError):
                save_capture(path, data, info)
            self.assertEqual(path.read_bytes(), b'firstsecond')

    def test_reject_truncated_empty_and_modified_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'capture.ac3'
            capture = SilentCapture(2)
            for chunk in (b'', b'123'):
                if chunk:
                    capture.write(chunk)
                data, info = capture_snapshot(capture)
                with self.assertRaises(LabError):
                    save_capture(path, data, info)
                self.assertFalse(path.exists())
            capture = SilentCapture(8)
            capture.write(b'abc')
            data, info = capture_snapshot(capture)
            with self.assertRaises(LabError):
                save_capture(path, b'abd', info)
            self.assertFalse(path.exists())


if __name__ == '__main__':
    unittest.main()