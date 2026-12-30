"""Static regression guards; these do not replace a MediaCodec/device test."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PausedPreviewContract(unittest.TestCase):
    def test_preview_is_opted_in_only_for_paused_path(self):
        bridge = (ROOT / 'rust/bridge/src/lib.rs').read_text(encoding='utf-8')
        self.assertIn('load_with_preview(&path_str, f64::from(start_time_sec), false, !initial_playing)', bridge)
        self.assertIn('status(id)', bridge)
        self.assertIn('Not frame readiness', bridge)

    def test_preview_neither_acks_seek_nor_updates_master_clock(self):
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        self.assertIn('let mut preview_landing = preview && !initial_playing;', playback)
        self.assertIn('if initial_playing || preview_landing {', playback)
        self.assertIn('if !preview_landing && epoch_v.load(Ordering::SeqCst) == current_epoch {', playback)
        self.assertIn('if !preview_landing { sync_v.update_master_clock(pts_sec); }', playback)
        self.assertGreaterEqual(playback.count('preview_landing = false;'), 3)
        self.assertIn('if initial_playing {\n                    let _ = out.start();', playback)


if __name__ == '__main__':
    unittest.main()