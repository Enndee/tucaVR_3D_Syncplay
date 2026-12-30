package com.tucavr.sync

import kotlinx.coroutines.CancellationException

internal enum class LiveRouteShutdownResult {
    REMOTE_STOP_NOT_ACKNOWLEDGED,
    NATIVE_MUTE_RELEASE_REJECTED,
    NATIVE_MUTE_RELEASED,
}

/** Release the local route mute only after the server confirms full teardown. */
internal suspend fun stopLiveRouteAndReleaseMute(
    stopRemote: suspend () -> Unit,
    releaseNativeMute: () -> Boolean,
): LiveRouteShutdownResult {
    try {
        stopRemote()
    } catch (cancelled: CancellationException) {
        throw cancelled
    } catch (_: Exception) {
        return LiveRouteShutdownResult.REMOTE_STOP_NOT_ACKNOWLEDGED
    }

    return if (releaseNativeMute()) {
        LiveRouteShutdownResult.NATIVE_MUTE_RELEASED
    } else {
        LiveRouteShutdownResult.NATIVE_MUTE_RELEASE_REJECTED
    }
}
