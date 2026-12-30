"""Source contracts; Android playback integration still requires a device build."""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class ClockAnchorContract(unittest.TestCase):
    def test_audio_trace_wraps_actual_reanchor_before_pcm_submission(self):
        text = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        section = text.split('let acoustic_pts = media_logic::sync::acoustic_audio_pts(', 1)[1].split('let head_rot =', 1)[0]
        self.assertLess(section.index('budget.audio()'), section.index('sync_a.update_audio_pts(acoustic_pts)'))
        self.assertLess(section.index('sync_a.update_audio_pts(acoustic_pts)'), section.index('Event::AudioAnchor'))
        for field in ('packet.pts()', 'packet.dts()', 'queue_sec: queued_samples as f64 / 96000.0', 'decoded_samples: samples.len()', 'after: sync_a.get_master_clock()'):
            self.assertIn(field, section)

    def test_video_only_reports_actual_landing_update(self):
        text = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        section = text.split('preroll.take_landing();', 1)[1].split('preview_landing = false;', 1)[0]
        self.assertIn('if !preview_landing { anchor_trace_v', section)
        self.assertLess(section.index('budget.video()'), section.index('sync_v.update_master_clock(pts_sec)'))
        self.assertLess(section.index('sync_v.update_master_clock(pts_sec)'), section.index('Event::VideoAnchor'))

    def test_runtime_writer_gate_and_no_private_strings_in_events(self):
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        self.assertIn('if media_logic::sync_diagnostics::enabled()', playback)
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        startup = activity[activity.rfind('if (isDebuggable)', 0, activity.index('nativeStartSyncDiagnostics(dir.absolutePath)')):activity.index('nativeStartSyncDiagnostics(dir.absolutePath)')]
        self.assertIn('if (isDebuggable)', startup)
        schema = (ROOT / 'rust/media-logic/src/sync_diagnostics.rs').read_text(encoding='utf-8')
        for name in ('AudioAnchor', 'VideoAnchor'):
            fields = schema.split(name + ' {', 1)[1].split('}', 1)[0]
            for forbidden in ('String', '&str', 'path', 'token', 'source', 'session'):
                self.assertNotIn(forbidden, fields)


if __name__ == '__main__':
    unittest.main()