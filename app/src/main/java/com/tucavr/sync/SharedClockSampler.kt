package com.tucavr.sync

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull

/**
 * Activity/session-owned diagnostic sample exchange. It never selects a start,
 * changes playback, or treats candidates as trusted timing permits.
 */
internal class SharedClockSampler(
    private val scope: CoroutineScope,
    private val window: SharedServerClient.ClockEstimateWindow =
        SharedServerClient.ClockEstimateWindow(capacity = MAX_SAMPLES),
    private val samplePeriodMs: Long = SAMPLE_PERIOD_MS,
    private val stopJoinTimeoutMs: Long = STOP_JOIN_TIMEOUT_MS,
) {
    private val lock = Any()
    private var generation = 0L
    private var job: Job? = null
    private var cancelInFlight: (() -> Unit)? = null

    init {
        require(samplePeriodMs > 0)
        require(stopJoinTimeoutMs > 0)
    }

    fun snapshot(): List<SharedServerClient.ClockEstimate> = window.snapshot()

    fun planLiveStart(
        client: SharedServerClient,
        ticket: SharedServerClient.LiveStartTicketInfo,
        policy: SharedServerClient.LiveStartClockPolicy,
    ): SharedServerClient.ClientMonotonicDeadlineWindowNs? =
        client.planScheduledLiveStart(ticket, window, policy)

    fun stop(binding: Long? = null) {
        stopAndCancel(binding)?.let { (oldJob, cancel) ->
            cancel?.invoke()
            oldJob?.cancel()
        }
    }

    suspend fun stopAndJoin(binding: Long? = null): Boolean {
        val stopped = stopAndCancel(binding) ?: return false
        stopped.second?.invoke()
        stopped.first?.cancel()
        // A platform disconnect is expected to wake HTTP I/O; keep the live
        // route fail-closed if a runtime fails to honor that contract.
        return withContext(Dispatchers.IO) {
            withTimeoutOrNull(stopJoinTimeoutMs) {
                stopped.first?.join()
                true
            } ?: false
        }
    }

    private fun stopAndCancel(binding: Long?): Pair<Job?, (() -> Unit)?>? = synchronized(lock) {
        if (binding != null && binding != generation) return@synchronized null
        generation++
        val oldJob = job
        job = null
        oldJob?.cancel()
        window.clear()
        val cancel = cancelInFlight
        cancelInFlight = null
        oldJob to cancel
    }

    fun start(client: SharedServerClient): Long {
        val fence = ClockExchangeFence()
        return start(
            exchangeClock = { withContext(Dispatchers.IO) { client.exchangeClockWithReceipt(fence) } },
            refreshRoster = { withContext(Dispatchers.IO) { client.fetchClockRoster(fence) } },
            cancelInFlight = fence::cancel,
        )
    }

    /** Injectable cycle boundaries let tests hold either network response in flight. */
    internal fun start(
        exchangeClock: suspend () -> Unit,
        refreshRoster: suspend () -> List<SharedServerClient.ClockEstimate>?,
        cancelInFlight: () -> Unit = {},
    ): Long {
        stop()
        return synchronized(lock) {
        generation++
        val runGeneration = generation
        window.clear()
        this.cancelInFlight = cancelInFlight
        job = scope.launch {
            while (isActive && isCurrent(runGeneration)) {
                try {
                    // Network cancellation is checked before the caller proceeds
                    // from exchange to receipt submission.
                    exchangeClock()
                    if (!isActive || !isCurrent(runGeneration)) break
                    val roster = refreshRoster()
                    if (!isActive || !replaceRosterIfCurrent(runGeneration, roster)) break
                } catch (cancelled: CancellationException) {
                    throw cancelled
                } catch (_: Exception) {
                    // Diagnostic sampling must never become a session/playback
                    // failure signal; retain only a complete, last-good roster.
                }
                delay(samplePeriodMs)
            }
        }
        runGeneration
        }
    }

    private fun isCurrent(runGeneration: Long): Boolean = synchronized(lock) {
        runGeneration == generation
    }

    private fun replaceRosterIfCurrent(
        runGeneration: Long,
        roster: List<SharedServerClient.ClockEstimate>?,
    ): Boolean = synchronized(lock) {
        if (runGeneration != generation) return@synchronized false
        if (roster == null) window.clear() else window.replaceRoster(roster)
        true
    }

    companion object {
        const val MAX_SAMPLES = 8
        const val SAMPLE_PERIOD_MS = 5_000L
        const val STOP_JOIN_TIMEOUT_MS = 2_000L
    }
}
