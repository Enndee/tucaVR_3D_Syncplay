"""Verify instrumentation is located on actual discard branches, not queue policy."""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class PacketLedgerContract(unittest.TestCase):
    def test_discard_sites_and_privacy(self):
        text = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        retain = text.split('// Retain the entire interleaved prefix without blocking video.', 1)[1].split('audio_bytes_queued_d.fetch_add', 1)[0]
        self.assertIn('prefix.push(TaggedPacket', retain)
        self.assertIn('readiness withheld', retain)
        attach = text.split('take_post_seek_options(&path, &binding)', 1)[1].split('} else { false }', 1)[0]
        self.assertNotIn('for tagged in audio_rx.try_iter()', attach)
        self.assertIn('report_skips(skip_epoch, skip_ledger, true, true, 1)', text)
        self.assertIn('report_skips(skip_epoch, skip_ledger, true, true, 2)', text)
        self.assertIn('if !skip_invalid { report_skips(skip_epoch, skip_ledger, true, true, 1); }', text)
        self.assertIn('if !skip_invalid { report_skips(skip_epoch, skip_ledger, true, true, 2); }', text)
        schema = (ROOT / 'rust/media-logic/src/sync_diagnostics.rs').read_text(encoding='utf-8')
        fields = schema.split('PacketDiscard {', 1)[1].split('}', 1)[0]
        for forbidden in ('String', '&str', 'path', 'token', 'session', 'source'):
            self.assertNotIn(forbidden, fields)
        fields = schema.split('AttachDiscard {', 1)[1].split('}', 1)[0]
        for forbidden in ('String', '&str', 'path', 'token', 'session', 'source'):
            self.assertNotIn(forbidden, fields)


if __name__ == '__main__':
    unittest.main()