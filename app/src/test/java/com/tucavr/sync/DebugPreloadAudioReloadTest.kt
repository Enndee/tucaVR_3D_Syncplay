package com.tucavr.sync

import org.junit.Assert.*
import org.junit.Test

class DebugPreloadAudioReloadTest {
    private val binding = DebugPreloadAudioReload.Binding("media", 4, 2, "/cache/video")

    @Test fun debugConsentAndExactPausedVerifiedBindingAreRequired() {
        for (bad in 0..6) {
            var touched = false
            var revoked = false
            val reload = DebugPreloadAudioReload(bad != 0)
            assertFalse(reload.reload(bad != 1, bad != 2, binding,
                if (bad == 3) binding.copy(revision = 5) else binding,
                bad != 4, bad != 5 && bad != 6,
                { touched = true; true }, { touched = true; 1 }, { revoked = true }))
            assertFalse(touched)
            assertTrue(revoked)
        }
    }

    @Test fun configIsImmediatelyFollowedByExactPausedReloadOnce() {
        assertFalse(binding.toString().contains(binding.path))
        assertFalse(binding.toString().contains(binding.mediaId))
        val events = mutableListOf<String>()
        val reload = DebugPreloadAudioReload(true)
        assertTrue(reload.reload(true, true, binding, binding, true, true,
            { events.add("configure"); true }, { events.add(it); 7 }, { events.add("revoke") }))
        assertEquals(listOf("configure", binding.path), events)
        assertTrue(reload.opened(7, binding, true) { events.add("revoke") })
        assertFalse(reload.reload(true, true, binding, binding, true, true,
            { error("reused") }, { error("reused") }, { error("reused") }))
        reload.invalidate { events.add("revoke") }
        reload.invalidate { events.add("twice") }
        assertEquals(listOf("configure", binding.path, "revoke"), events)
    }

    @Test fun staleFailedOrThrowingOpenRevokesAndCannotRetry() {
        for (mode in 0..3) {
            var revocations = 0
            val reload = DebugPreloadAudioReload(true)
            val started = reload.reload(true, true, binding, binding, true, true,
                { true }, { if (mode == 0) 0 else if (mode == 1) throw IllegalStateException() else 8 },
                { revocations++ })
            if (mode >= 2) {
                assertTrue(started)
                assertFalse(reload.opened(if (mode == 2) 9 else 8,
                    if (mode == 3) binding.copy(preloadEpoch = 3) else binding, true) { revocations++ })
            } else assertFalse(started)
            assertEquals(1, revocations)
            assertFalse(reload.reload(true, true, binding, binding, true, true, { true }, { 8 }, {}))
        }
    }
}