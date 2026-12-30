package com.tucavr.sync

/** Pure decision only; opening media must never post a session update. */
internal object SharedFollowerPolicy {
    fun matchesSilentLanding(target: Double, landed: Double?): Boolean =
        target.isFinite() && target >= 0 && landed != null && landed.isFinite() &&
            landed >= target && landed - target <= 2.0

    /** A deliberate server pause can carry a seek; a locally forced pause cannot. */
    fun mayCorrect(seekWindow: Boolean, serverPlaying: Boolean, canPlay: Boolean, mediaReady: Boolean): Boolean =
        seekWindow && mediaReady && (!serverPlaying || canPlay)

    enum class Action { WAIT, PAUSE, OPEN, APPLY }

    fun decide(activeId: String?, authoritativeId: String?, hasProxy: Boolean): Action = when {
        authoritativeId == null -> if (hasProxy) Action.PAUSE else Action.WAIT
        authoritativeId != activeId || !hasProxy -> Action.OPEN
        else -> Action.APPLY
    }

    /** Reattach after a selection, but never replace a newer server connection. */
    fun rejoinAfterSelection(sameClient: Boolean, hasClient: Boolean, polling: Boolean, sourceChanged: Boolean): Boolean =
        if (hasClient && !sameClient) false else !hasClient || !polling || sourceChanged
}