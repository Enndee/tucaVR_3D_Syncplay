package com.tucavr.sync

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicInteger

class SharedClockSamplerTest {
    private val clientA = "a".repeat(32)
    private val clientB = "b".repeat(32)
    private val server = "c".repeat(32)

    private fun roster() = listOf(
        SharedServerClient.ClockExchange(clientA, 100, server, 210, 214, 150).estimate(),
        SharedServerClient.ClockExchange(clientB, 200, server, 220, 224, 250).estimate(),
    )

    @Test fun samplesAndRefreshesCompleteRosterUntilSessionStops() = runBlocking {
        val sampler = SharedClockSampler(this, samplePeriodMs = 10)
        val exchanges = AtomicInteger()
        val refreshes = AtomicInteger()
        val binding = sampler.start(
            exchangeClock = { exchanges.incrementAndGet() },
            refreshRoster = { refreshes.incrementAndGet(); roster() },
        )

        withTimeout(1_000) {
            while (sampler.snapshot().size != 2 || refreshes.get() < 1) delay(1)
        }
        assertEquals(setOf(clientA, clientB), sampler.snapshot().map { it.clientClockId }.toSet())
        assertTrue(exchanges.get() >= 1)
        assertEquals(8, SharedClockSampler.MAX_SAMPLES)
        assertEquals(5_000L, SharedClockSampler.SAMPLE_PERIOD_MS)

        sampler.stop(binding)
        assertTrue(sampler.snapshot().isEmpty())
    }

    @Test fun incompleteRosterClearsCandidatesAndTransientFailurePreservesLastGoodRoster() = runBlocking {
        val sampler = SharedClockSampler(this, samplePeriodMs = 10)
        val refreshes = AtomicInteger()
        val binding = sampler.start(
            exchangeClock = {},
            refreshRoster = {
                when (refreshes.incrementAndGet()) {
                    1 -> roster()
                    2 -> null
                    else -> error("diagnostic transport unavailable")
                }
            },
        )
        withTimeout(1_000) {
            while (refreshes.get() < 1 || sampler.snapshot().size != 2) delay(1)
        }
        withTimeout(1_000) {
            while (refreshes.get() < 2 || sampler.snapshot().isNotEmpty()) delay(1)
        }
        sampler.stop(binding)
        assertTrue(sampler.snapshot().isEmpty())

        val secondSampler = SharedClockSampler(this, samplePeriodMs = 10)
        val secondRefreshes = AtomicInteger()
        val secondBinding = secondSampler.start(
            exchangeClock = {},
            refreshRoster = {
                if (secondRefreshes.incrementAndGet() == 1) roster()
                else if (secondRefreshes.get() == 2) error("transient diagnostic failure")
                else roster()
            },
        )
        withTimeout(1_000) {
            while (secondRefreshes.get() < 3 || secondSampler.snapshot().size != 2) delay(1)
        }
        assertEquals(setOf(clientA, clientB), secondSampler.snapshot().map { it.clientClockId }.toSet())
        secondSampler.stop(secondBinding)
    }

    @Test fun stopAndSupersedingSessionFenceLateRosterResponses() = runBlocking {
        val sampler = SharedClockSampler(this, samplePeriodMs = 10)
        val oldRosterPending = CompletableDeferred<Unit>()
        val oldRosterRelease = CompletableDeferred<List<SharedServerClient.ClockEstimate>?>()
        val oldBinding = sampler.start(
            exchangeClock = {},
            refreshRoster = {
                oldRosterPending.complete(Unit)
                withContext(NonCancellable) { oldRosterRelease.await() }
            },
        )
        withTimeout(1_000) { oldRosterPending.await() }
        sampler.stop(oldBinding)
        oldRosterRelease.complete(roster())
        delay(20)
        assertTrue(sampler.snapshot().isEmpty())

        val stalePending = CompletableDeferred<Unit>()
        val staleRelease = CompletableDeferred<List<SharedServerClient.ClockEstimate>?>()
        val staleBinding = sampler.start(
            exchangeClock = {},
            refreshRoster = {
                stalePending.complete(Unit)
                withContext(NonCancellable) { staleRelease.await() }
            },
        )
        withTimeout(1_000) { stalePending.await() }
        val currentBinding = sampler.start(
            exchangeClock = {},
            refreshRoster = { roster() },
        )
        assertFalse(staleBinding == currentBinding)
        withTimeout(1_000) { while (sampler.snapshot().size != 2) delay(1) }

        sampler.stop(staleBinding)
        assertEquals(setOf(clientA, clientB), sampler.snapshot().map { it.clientClockId }.toSet())
        staleRelease.complete(emptyList())
        delay(20)
        assertEquals(setOf(clientA, clientB), sampler.snapshot().map { it.clientClockId }.toSet())
        sampler.stop(currentBinding)
        assertTrue(sampler.snapshot().isEmpty())
    }

    @Test fun joinTimeoutReportsNotStoppedAndLiveCommitPolicyRemainsClosed() = runBlocking {
        val sampler = SharedClockSampler(this, samplePeriodMs = 10, stopJoinTimeoutMs = 10)
        val requestPending = CompletableDeferred<Unit>()
        val releaseRequest = CompletableDeferred<List<SharedServerClient.ClockEstimate>?>()
        val binding = sampler.start(
            exchangeClock = {},
            refreshRoster = {
                requestPending.complete(Unit)
                withContext(NonCancellable) { releaseRequest.await() }
            },
        )
        withTimeout(1_000) { requestPending.await() }

        assertFalse(sampler.stopAndJoin(binding))
        assertFalse(LiveRoutePolicy.mayCommit(
            leader = true, acknowledged = true, alreadyCommitted = false,
            clockSamplerStopped = false))

        releaseRequest.complete(roster())
        withTimeout(1_000) {
            while (sampler.snapshot().isNotEmpty()) delay(1)
        }
    }
}