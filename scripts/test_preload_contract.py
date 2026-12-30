import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PreloadContract(unittest.TestCase):
    def test_identity_and_atomic_verified_download(self):
        client = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf8')
        cache = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedPreloadCache.kt').read_text(encoding='utf8')
        self.assertIn('/api/v1/media/$checked/identity', client)
        self.assertIn('Regex("[0-9a-f]{64}")', client)
        self.assertIn('count == identity.size && hex(digest.digest()) == identity.sha256', cache)
        self.assertIn('File.createTempFile("preload-", ".partial", directory)', cache)
        self.assertIn('partial.renameTo(dest)', cache)
        self.assertIn('finally { partial.delete() }', cache)
        self.assertIn('conn.instanceFollowRedirects = false', cache)
        self.assertIn('if (!active()) throw CancellationException()', cache)
        self.assertIn('candidate.canonicalFile.parentFile == importDirectory.canonicalFile', cache)
        self.assertIn('count == identity.size && hex(digest.digest()) == identity.sha256', cache)

    def test_local_source_is_shared_and_not_registered_while_downloading(self):
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf8')
        self.assertIn('PlaybackSource.LocalFile(path, local.length())', activity)
        self.assertIn('nativeSyncApplyState(path, projected', activity)
        self.assertIn('nativeBarrierSeek(path, barrier.target', activity)
        self.assertIn('sharedMediaId == state.mediaId && sharedSourcePath != null', activity)
        self.assertIn('sharedPreloadId != state.mediaId', activity)
        self.assertIn('"3DSync_Test"', activity)

    def test_epoch_bound_heartbeats_and_fail_closed(self):
        client = (ROOT / 'app/src/main/java/com/tucavr/sync/SharedServerClient.kt').read_text(encoding='utf8')
        activity = (ROOT / 'app/src/main/java/com/tucavr/VRActivity.kt').read_text(encoding='utf8')
        for field in ('"/api/v1/preload"', '"preload_required"', '"preload_epoch"', '"sha256"', '"size"'):
            self.assertIn(field, client)
        self.assertIn('sharedPreloadEpoch != state.preloadEpoch', activity)
        self.assertIn('client.preload(preloadMediaId, state.preloadEpoch, identity)', activity)
        self.assertIn('sharedPreloadResult != null && sharedMediaId == state.mediaId', activity)
        self.assertIn('nativePlayVideoPausedMode(path, state.silentPcmProbe)', activity)
        self.assertIn('sharedPreloadOpenRequest = nativePlayVideoPausedMode(path, state.silentPcmProbe)', activity)
        self.assertIn('nativePausedOpenStatus(sharedPreloadOpenRequest)', activity)
        self.assertIn('sharedPreloadOpened = openStatus == 1', activity)
        self.assertIn('matchesPreloadSource && sharedPreloadOpened', activity)
        self.assertIn('if (heartbeat.isFailure)', activity)
        self.assertIn('val mediaReady = !sharedPreloadMode || (state.preloadRequired && sharedPreloadOpened)', activity)
        self.assertIn('mediaReady && (!sharedPreloadMode || state.preloadReady)', activity)


if __name__ == '__main__':
    unittest.main()