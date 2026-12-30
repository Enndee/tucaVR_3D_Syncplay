import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SeekBarrierContract(unittest.TestCase):
    def test_landing_requires_request_target_and_epoch(self):
        logic = (ROOT / 'rust/media-logic/src/seek_landing.rs').read_text(encoding='utf8')
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf8')
        self.assertIn('self.request == Some((id, target))', logic)
        self.assertIn('pts >= target', logic)
        self.assertIn('epoch == current_epoch && id != 0', playback)
        self.assertIn('epoch_v.load(Ordering::SeqCst) == current_epoch', playback)

    def test_barrier_is_paused_and_acknowledges_decoded_pts(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf8')
        bridge = (ROOT / 'rust/bridge/src/lib.rs').read_text(encoding='utf8')
        self.assertIn('nativeBarrierSeek(path, barrier.target, id)', activity)
        self.assertIn('client.readiness(barrier, landed)', activity)
        self.assertIn('controller.pause()', bridge)
        self.assertNotIn('client.readiness(barrier, state.position)', activity)

    def test_protocol_fields_and_bounded_poll(self):
        client = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf8')
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf8')
        for field in ('seek_landing_v1', 'target_seconds', 'landed_pts_seconds', 'seek_barrier'):
            self.assertIn(field, client)
        self.assertIn('readTimeout: Int = 1000', client)
        self.assertIn('delay(250)', activity)

    def test_full_packet_send_is_interrupted_without_losing_command(self):
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf8')
        self.assertIn('if !commands.is_empty() { return PacketSend::Interrupted; }', playback)
        self.assertIn('full_paused_queue_yields_to_seek_without_consuming_command', playback)
        self.assertIn('for tagged in video_rx_d.try_iter()', playback)
        self.assertIn('for tagged in audio_rx_d.try_iter()', playback)
        self.assertIn('if barrier_preroll {', playback)
        self.assertIn('prefix.push(TaggedPacket', playback)
        self.assertIn('if !seek_ok', playback)

    def test_selection_and_play_request_policy_in_same_update(self):
        client = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf8')
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf8')
        ui = (ROOT / 'app/src/main/java/com/tucavr/screens/NetworkHomeScreen.kt').read_text(encoding='utf8')
        policy = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedReadinessPolicy.kt').read_text(encoding='utf8')
        self.assertIn('body.put("readiness_required", readinessRequired)', client)
        self.assertIn('active.selectMedia(entry.id, preloaded, state)', ui)
        self.assertIn('preloadRequired = preloaded', client)
        self.assertIn('readinessRequired = SharedReadinessPolicy.requiredForPlay(current.audioEnabled, !preloaded)', client)
        self.assertIn('SharedReadinessPolicy.requiredForPlay(state.audioEnabled, desired)', activity)
        self.assertIn('if (audioEnabled && playing) true else null', policy)
        self.assertIn('seek_readiness_timeout', policy)
        self.assertIn('seek_readiness_no_participants', policy)
        self.assertIn('errorMessage(state.barrierError)', activity)

    def test_thumbsticks_route_through_shared_seek_policy(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf8')
        for name in ('native/src/vr_player_input_vulkan.h', 'native/src/vr_player_app.cpp'):
            source = (ROOT / name).read_text(encoding='utf8')
            self.assertNotIn('seek_video_playback(target)', source, name)
            self.assertIn('"onNativeSeekRequested", "(Lcom/tucavr/VRActivity;F)V"', source, name)
        self.assertIn('activity.requestPlaybackSeek(position)', activity)
        self.assertIn('client.update(position = position.toDouble().coerceAtLeast(0.0)', activity)
        self.assertIn('nativeSeekVideo(position)', activity)


if __name__ == '__main__':
    unittest.main()