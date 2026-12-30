package com.tucavr.sync

/** A null policy leaves legacy/no-PC-audio sessions unchanged. */
internal object SharedReadinessPolicy {
    fun requiredForPlay(audioEnabled: Boolean, playing: Boolean): Boolean? =
        if (audioEnabled && playing) true else null

    fun errorMessage(error: String?): String? = when (error) {
        "seek_readiness_no_participants" -> "No headset registered for readiness. Playback is paused; reconnect and press Play to retry."
        "seek_readiness_timeout" -> "Headset readiness timed out. Playback is paused; check the headsets and press Play to retry."
        else -> null
    }
}