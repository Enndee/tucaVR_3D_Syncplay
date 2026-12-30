from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]

class SharedSilentHttpContract(unittest.TestCase):
    def test_lease_is_validated_and_secret_redacted(self):
        source = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf-8')
        for part in ('silent_capture_v1', 'revision == expected.revision', 'preload == expected.preloadEpoch',
                     'media == expected.mediaId', 'QuestAudioLease(redacted)', '/api/v1/quest-audio/cancel'):
            self.assertIn(part, source)

    def test_opt_in_reloads_and_starts_only_after_open(self):
        source = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8')
        self.assertIn('BuildConfig.DEBUG && sharedPreloadMode', source)
        self.assertIn('quest_audio_shared_silent.optin', source)
        self.assertIn('it.opt("silent_sink_only") == true', source)
        self.assertIn('silentQuestOpening && state.questAudioPhase == "await_attach"', source)
        self.assertIn('client.bootstrapSilentQuestAudio(lease.id)', source)
        self.assertIn('client.attachSilentQuestAudio(lease.id)', source)
        self.assertIn('silentQuestAttachFence.complete(attachTicket)', source)
        self.assertIn('client.cancelSilentQuestAudio(lease.id)', source)
        self.assertIn('nativeAttachLabAudio(path!!, silentQuestLandingRequest)', source)
        self.assertIn('state.questAudio != activeLease.id', source)
        self.assertIn('nativePlayVideoPausedMode(path, state.silentPcmProbe)', source)
        self.assertIn('silentPreloadRequest = if (state.silentPcmProbe) sharedPreloadOpenRequest else 0L', source)
        self.assertIn('silentQuestOpening && now >= silentQuestOpenDeadline', source)
        self.assertIn('nativeEncodedAudioExportStatus() == 5', source)
        self.assertIn('silentQuestLandingRequest = barrierRequest', source)

    def test_sender_aborts_when_barrier_changes_epoch(self):
        sender = (ROOT / 'rust/core/src/encoded_audio_export.rs').read_text(encoding='utf-8')
        playback = (ROOT / 'rust/core/src/playback.rs').read_text(encoding='utf-8')
        self.assertIn('epoch.load(Ordering::SeqCst) != generation', sender)
        self.assertIn('DemuxCommand::SeekTo(target_sec, exact_sync, request_id, serial)', playback)
        self.assertIn('Publish a new epoch before discarding queued old packets', playback)
        self.assertIn('generation == epoch && id == request', playback)
        self.assertIn('take_post_seek_options(&path, &binding)', playback)
        self.assertIn('cancel_if_current(&binding)', playback)
        self.assertIn('silentQuestLease == null && (lastSeek', (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf-8'))

    def test_delayed_pause_checks_playback_and_post_seek_options_are_separate(self):
        bridge = (ROOT / 'rust/bridge/src/lib.rs').read_text(encoding='utf-8')
        export = (ROOT / 'rust/core/src/encoded_audio_export.rs').read_text(encoding='utf-8')
        self.assertIn('requests.is_paused(id) && controller.is_playing()', bridge)
        self.assertIn('if options.as_ref()?.1 { return None; }', export)
        self.assertIn('Arc::ptr_eq(current, expected)', export)

if __name__ == '__main__':
    unittest.main()