"""Integration source checks; these do not replace Android/device tests."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SharedLabPreloadContract(unittest.TestCase):
    def test_private_command_precedes_shared_paused_open(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        block = activity.split('// Private debug-only command, exact cached path', 1)[1].split('} else nativePlayVideo', 1)[0]
        self.assertLess(block.index('consumeLabAudio(path)'), block.index('nativePlayVideoPausedMode(path, state.silentPcmProbe)'))
        self.assertIn('sharedPreloadOpenRequest = nativePlayVideoPausedMode(path, state.silentPcmProbe)', block)
        self.assertIn('silentPreloadRequest = if (state.silentPcmProbe) sharedPreloadOpenRequest else 0L', block)
        self.assertIn('nativeCancelLabAudio()', block)
        self.assertIn('consumingSharedLabAudio && json.opt("silent_sink_only") != true', activity)
        self.assertIn('if (!BuildConfig.DEBUG) return', activity)

    def test_cancellation_revokes_pending_configuration_and_mute_guard(self):
        source = (ROOT / 'rust/core/src/encoded_audio_export.rs').read_text(encoding='utf-8')
        cancel = source.split('pub fn cancel_lab_session()', 1)[1].split('pub(crate) fn take_options', 1)[0]
        self.assertIn('*current = None', cancel)
        self.assertIn('shared_route_mute().invalidate_reason(6)', cancel)
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        self.assertIn('cancelSharedLabAudio()', activity.split('internal fun cancelSharedPreload()', 1)[1].split('internal fun sharedPreloadStatus()', 1)[0])
        for name in ('vr_player_app.cpp', 'vr_player_jni_vulkan.cpp'):
            self.assertIn('Java_com_tucavr_VRActivity_nativeCancelLabAudio', (ROOT / 'native/src' / name).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()