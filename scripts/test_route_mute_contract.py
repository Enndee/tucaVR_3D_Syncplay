"""Source-level integration guards; these do not exercise Android or Oboe."""
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class RouteMuteContract(unittest.TestCase):
    def test_pre_attach_arm_failure_has_separate_local_and_server_diagnostics(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        block = activity.split('if (liveId != null && state.questAudioPhase == "await_attach")', 1)[1].split(
            'if (liveId != null && state.questAudioPhase == "playing")', 1)[0]
        self.assertIn('syncPath(403, 15)', block)
        self.assertIn('syncPath(403, 16)', block)
        self.assertIn('syncPath(405, status)', block)
        self.assertIn('native armed snapshot failed status=', block)
        self.assertIn('armed acknowledgement failed http=$status', block)
        self.assertIn('stopLiveQuest(client, liveId); cancelSharedLabAudio(); continue', block)

    def test_callback_gate_overrides_volume_and_discontinuities_revoke(self):
        source = (ROOT / 'rust/audio/src/output.rs').read_text(encoding='utf-8')
        queue = (ROOT / 'rust/audio/src/output_queue.rs').read_text(encoding='utf-8')
        frames = (ROOT / 'rust/audio/src/stereo_frames.rs').read_text(encoding='utf-8')
        self.assertIn('self.receiver.render(audio_data, volume, &self.underrun_count, |frames|', source)
        self.assertIn('self.route_mute.silence(self.output_generation, slice);', source)
        self.assertLess(queue.index('stereo_frames::render(receiver, output, volume, underruns);'),
                        queue.index('finish(output);'))
        self.assertIn('*frame = (left * volume, right * volume);', frames)
        for name, reason in (('flush', 2), ('pause', 3), ('stop', 4)):
            section = source.split('pub fn ' + name + '(', 1)[1].split('\n    }', 1)[0]
            self.assertIn(f'self.route_mute.invalidate_reason({reason});', section)

    def test_recreated_output_uses_shared_gate_and_invalidates_confirmation(self):
        source = (ROOT / 'rust/audio/src/output.rs').read_text(encoding='utf-8')
        self.assertIn('let route_mute = shared_route_mute();', source)
        self.assertLess(source.index('route_mute.register_output();'), source.index('.open_stream()?;'))

    def test_no_activity_activation(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        self.assertNotIn('nativeConfigureEncodedAudio', activity)
        self.assertNotIn('nativePrepareRouteMute', activity)
        cancel = activity.split('private fun cancelSharedLabAudio()', 1)[1].split(
            'internal fun cancelSharedPreload()', 1)[0]
        self.assertIn('if (stopped.isSuccess)', cancel)
        self.assertIn('nativeReleaseRouteMuteAfterRemoteStop(lease.id.epoch, lease.id.session, lease.source)', cancel)
        self.assertIn('silent_cancel_not_acknowledged_mute_retained', cancel)

    def test_bound_status_is_read_only_and_available_in_both_renderers(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        bridge = (ROOT / 'rust/bridge/src/lib.rs').read_text(encoding='utf-8')
        self.assertIn('isDebuggable && nativeRouteMuteCallbackStatus(epoch, session, source) == 1', activity)
        self.assertIn('.confirmed(epoch as u64, session, source)', bridge)
        for path in ('native/src/vr_player_app.cpp', 'native/src/vr_player_jni_vulkan.cpp'):
            source = (ROOT / path).read_text(encoding='utf-8')
            self.assertEqual(source.count('Java_com_tucavr_VRActivity_nativeRouteMuteCallbackStatus('), 1)
            self.assertIn('routeMuteCallbackStatus(env, epoch, session, source)', source)

    def test_bound_runtime_caller_and_encoded_tap_precedes_decode(self):
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        bridge = (ROOT / 'rust/bridge/src/lib.rs').read_text(encoding='utf-8')
        self.assertNotIn('.route_mute()', playback)
        self.assertIn('expected_path: path', bridge)
        self.assertIn('take_options(path)', playback)
        export = (ROOT / 'rust/core/src/encoded_audio_export.rs').read_text(encoding='utf-8')
        self.assertIn('o.expected_path != path', export)
        self.assertIn('.prepare(o.route_epoch, &o.session, &o.source)', export)
        self.assertLess(export.index('while !playing.lock()'),
                        export.index('let deadline = std::time::Instant::now()'))
        self.assertLess(export.index('let deadline = std::time::Instant::now()'),
                        export.index('while !mute.confirmed'))
        for stage in ('mute_prepared', 'waiting_for_mute_callback', 'mute_wait_failed',
                      'mute_callback_confirmed', 'connecting_receiver'):
            self.assertIn(stage, export)
        tap = playback.index('tap.packet(current_epoch, &packet);')
        decode = playback.index('ad.decode(&packet)', tap)
        self.assertLess(tap, decode)

    def test_demux_read_packet_is_discarded_if_epoch_changes_while_blocked(self):
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        helper = (ROOT / 'rust/media-logic/src/session.rs').read_text(encoding='utf-8')
        read = playback.index('read_packet_for_epoch(\n                    current_epoch,')
        check = playback.index('|| epoch_d.load(Ordering::SeqCst),', read)
        dispatch = playback.index('match read {', check)
        self.assertIn('|| demuxer.read_packet(),', playback[read:check])
        self.assertLess(check, dispatch)
        self.assertIn('let result = read();', helper)
        self.assertIn('(epoch_before_read == epoch_after_read()).then_some(result)', helper)

    def test_private_one_shot_is_debug_gated(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        entry = activity.split('private fun consumeLabAudio(path: String)', 1)[1].split('\n    }', 1)[0]
        self.assertIn('if (!BuildConfig.DEBUG) return', entry)
        self.assertIn('command.renameTo(claimed)', entry)
        self.assertIn('expected != path', entry)
        self.assertIn('allow_plaintext_lan', entry)
        self.assertIn('claimed.delete()', entry)
        for stage in ('command_claimed', 'command_size_rejected',
                      'command_path_or_consent_rejected', 'native_configuration_rejected',
                      'command_parse_or_configuration_error', 'status_publish_failed'):
            self.assertIn(stage, entry)
        self.assertIn('consumeLabAudio(filePath)', activity)
        self.assertIn('private var sequence = 0L', entry)
        self.assertIn('.put("sequence", ++sequence)', entry)
        self.assertLess(entry.index('if (generation != labStatusGeneration) return'),
                        entry.index('.put("sequence", ++sequence)'))


if __name__ == '__main__':
    unittest.main()
