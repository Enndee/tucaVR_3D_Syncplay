package com.tucavr.sync

/**
 * One-shot coordinator for a SILENT debug preload experiment. It deliberately
 * has no network or native implementation: the caller must supply a trusted
 * staged lease and implement revocation. Never use this as an audio route ACK.
 * All calls, including native callbacks and session invalidation, must be
 * serialized on the same thread.
 */
internal class DebugPreloadAudioReload(private val debugBuild: Boolean) {
    data class Binding(val mediaId: String, val revision: Long, val preloadEpoch: Long, val path: String) {
        override fun toString(): String = "Binding(redacted)"
    }
    private var binding: Binding? = null
    private var openRequest = 0L
    private var attempted = false

    /** A fresh instance is required after any attempt, including a failure. */
    fun reload(
        optedIn: Boolean,
        silentSinkOnly: Boolean,
        expected: Binding,
        current: Binding,
        paused: Boolean,
        verifiedCachedFile: Boolean,
        configure: () -> Boolean,
        openPaused: (String) -> Long,
        revoke: () -> Unit,
    ): Boolean {
        if (attempted) return false
        attempted = true
        if (!debugBuild || !optedIn || !silentSinkOnly || !paused || !verifiedCachedFile ||
            expected != current || expected.mediaId.isBlank() || expected.path.isBlank() ||
            expected.revision < 0 || expected.preloadEpoch <= 0) {
            revoke()
            return false
        }
        binding = expected
        return try {
            if (!configure()) { binding = null; revoke(); false }
            else {
                val request = openPaused(expected.path)
                if (request <= 0) { binding = null; revoke(); false }
                else { openRequest = request; true }
            }
        } catch (failure: Exception) {
            binding = null
            revoke()
            false
        }
    }

    /** An open result is useful only while its full session binding is current. */
    fun opened(request: Long, current: Binding, succeeded: Boolean, revoke: () -> Unit): Boolean {
        if (binding == null) return false
        if (request != openRequest || binding != current || !succeeded) {
            invalidate(revoke)
            return false
        }
        return true
    }

    fun invalidate(revoke: () -> Unit) {
        if (binding != null) {
            binding = null
            openRequest = 0
            revoke()
        }
    }
}