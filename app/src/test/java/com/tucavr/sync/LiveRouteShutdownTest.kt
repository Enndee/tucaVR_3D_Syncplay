package com.tucavr.sync

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class LiveRouteShutdownTest {
    @Test fun releasesNativeMuteOnlyAfterRemoteTeardownAcknowledgement() = runBlocking {
        val order = mutableListOf<String>()
        val result = stopLiveRouteAndReleaseMute(
            stopRemote = { order += "server_teardown_ack" },
            releaseNativeMute = { order += "native_release"; true },
        )

        assertEquals(LiveRouteShutdownResult.NATIVE_MUTE_RELEASED, result)
        assertEquals(listOf("server_teardown_ack", "native_release"), order)
    }

    @Test fun keepsNativeMuteWhenRemoteTeardownIsNotAcknowledged() = runBlocking {
        var releaseAttempted = false
        val result = stopLiveRouteAndReleaseMute(
            stopRemote = { error("teardown not acknowledged") },
            releaseNativeMute = { releaseAttempted = true; true },
        )

        assertEquals(LiveRouteShutdownResult.REMOTE_STOP_NOT_ACKNOWLEDGED, result)
        assertFalse(releaseAttempted)
    }

    @Test fun propagatesCancellationWithoutReleasingNativeMute() {
        var releaseAttempted = false
        assertThrows(CancellationException::class.java) {
            runBlocking {
                stopLiveRouteAndReleaseMute(
                    stopRemote = { throw CancellationException("cancelled") },
                    releaseNativeMute = { releaseAttempted = true; true },
                )
            }
        }
        assertFalse(releaseAttempted)
    }

    @Test fun reportsNativeReleaseRejectionAfterRemoteStop() = runBlocking {
        var remoteStopped = false
        val result = stopLiveRouteAndReleaseMute(
            stopRemote = { remoteStopped = true },
            releaseNativeMute = { false },
        )

        assertTrue(remoteStopped)
        assertEquals(LiveRouteShutdownResult.NATIVE_MUTE_RELEASE_REJECTED, result)
    }
}
