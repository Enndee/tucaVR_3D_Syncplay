package com.tucavr.sync

/** Retry is bounded in time, never silently overrides an explicit user cancellation. */
internal class SharedPreloadRetry {
    private var failures = 0
    private var retryAt = 0L
    private var cancelled = false

    fun cancel() { cancelled = true }
    fun reset() { failures = 0; retryAt = 0; cancelled = false }
    fun succeeded() { failures = 0; retryAt = 0 }
    fun failed(now: Long) {
        failures = (failures + 1).coerceAtMost(5)
        retryAt = now + (1000L shl failures).coerceAtMost(30000L)
    }
    fun mayRetry(now: Long) = !cancelled && now >= retryAt
}