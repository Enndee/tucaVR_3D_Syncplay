"""Source guard; not a replacement for real playback concurrency tests."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class AudioFlushFailureContract(unittest.TestCase):
    def test_both_audio_flush_failures_cancel_landing_and_stop_generation(self):
        text = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf8')
        blocks = text.split('if out.flush().is_err() {')[1:]
        self.assertEqual(len(blocks), 2)
        for block in blocks:
            failure = block.split('}', 1)[0]
            self.assertIn('SeekLanding::terminate(&is_running_a, &landing_result_a)', failure)
            self.assertIn('break;', failure)

    def test_landing_rejects_stopped_generation(self):
        text = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf8')
        block = text.split('pub fn barrier_landing', 1)[1].split('\n    }', 1)[0]
        self.assertIn('is_running_handle()', block)
        self.assertIn('let running = running_handle.lock().unwrap();', block)
        self.assertIn('if !*running { return None; }', block)


if __name__ == '__main__':
    unittest.main()