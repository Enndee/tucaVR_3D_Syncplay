package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Collections
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

class BarrierRequestIdAllocatorTest {
    @Test fun completedBarrierNeedsNewerRevisionAndDelayedSnapshotIsRejected() {
        val gate = BarrierOwnerGate()
        val session = gate.startSession(gate.newOwner())!!
        val barrier = "bootstrap-barrier"
        assertTrue(gate.observe(session, 2, barrier))
        assertEquals(BarrierOwnerGate.Result.ACCEPTED, gate.submit(session, barrier) { 1 })
        assertFalse(gate.observe(session, 2, null))
        assertTrue(gate.observe(session, 3, null))
        assertFalse(gate.observe(session, 2, barrier))
        assertEquals(BarrierOwnerGate.Result.STALE, gate.submit(session, barrier) { error("obsolete") })
    }

    @Test fun exhaustsWithoutWrappingOrReusing() {
        val allocator = BarrierRequestIdAllocator()
        for (expected in 1L..65_536L) assertEquals(expected, allocator.allocate())
        repeat(3) { assertNull(allocator.allocate()) }
    }

    @Test fun concurrentCallersGetDistinctIds() {
        val allocator = BarrierRequestIdAllocator()
        val ids = Collections.synchronizedSet(mutableSetOf<Long>())
        val start = CountDownLatch(1)
        val workers = (1..8).map {
            thread {
                start.await()
                repeat(2_000) { ids.add(allocator.allocate()!!) }
            }
        }
        start.countDown()
        workers.forEach { it.join() }
        assertEquals(16_000, ids.size)
        assertEquals(16_001L, allocator.allocate())
    }

    @Test fun oldOwnerCannotSubmitAfterReplacement() {
        val gate = BarrierOwnerGate()
        val old = gate.startSession(gate.newOwner())!!
        assertTrue(gate.observe(old, 1, "old"))
        assertEquals(BarrierOwnerGate.Result.RETRY, gate.submit(old, "old") { 0 })
        val newer = gate.startSession(gate.newOwner())!!
        assertTrue(gate.observe(newer, 2, "new"))
        assertEquals(BarrierOwnerGate.Result.ACCEPTED, gate.submit(newer, "new") { 1 })
        var called = false
        assertEquals(BarrierOwnerGate.Result.STALE, gate.submit(old, "old") { called = true; 1 })
        assertFalse(called)
        assertEquals(2L, gate.requestId(newer, "new"))
    }

    @Test fun terminalDoesNotRetryAndNewRevisionCannotReviveOldSnapshot() {
        val gate = BarrierOwnerGate()
        val session = gate.startSession(gate.newOwner())!!
        assertTrue(gate.observe(session, 4, "one"))
        assertEquals(BarrierOwnerGate.Result.TERMINAL, gate.submit(session, "one") { -1 })
        assertEquals(BarrierOwnerGate.Result.TERMINAL, gate.submit(session, "one") { error("retried") })
        assertTrue(gate.observe(session, 5, "two"))
        assertFalse(gate.observe(session, 4, "one"))
        assertFalse(gate.observe(session, 5, "one"))
        assertEquals(BarrierOwnerGate.Result.STALE, gate.submit(session, "one") { error("stale") })
        assertEquals(BarrierOwnerGate.Result.ACCEPTED, gate.submit(session, "two") { 1 })
    }

    @Test fun oldCloseCannotRevokeNewOwnerAndBusyRetainsId() {
        val gate = BarrierOwnerGate()
        val owner = gate.newOwner()
        val session = gate.startSession(owner)!!
        assertTrue(gate.observe(session, 1, "barrier"))
        var first = 0L
        assertEquals(BarrierOwnerGate.Result.RETRY, gate.submit(session, "barrier") { first = it; 0 })
        assertEquals(BarrierOwnerGate.Result.ACCEPTED, gate.submit(session, "barrier") { assertEquals(first, it); 1 })
        val newOwner = gate.newOwner()
        val newer = gate.startSession(newOwner)!!
        gate.closeOwner(owner)
        gate.closeSession(session)
        assertTrue(gate.current(newer))
        gate.closeOwner(newOwner)
        assertFalse(gate.current(newer))
    }

    @Test fun ownerChangeSerializesWithInFlightNativeSubmission() {
        val gate = BarrierOwnerGate()
        val old = gate.startSession(gate.newOwner())!!
        assertTrue(gate.observe(old, 1, "old"))
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val changed = CountDownLatch(1)
        val worker = thread {
            gate.submit(old, "old") { entered.countDown(); release.await(); 1 }
        }
        assertTrue(entered.await(5, TimeUnit.SECONDS))
        val replacement = thread { gate.newOwner(); changed.countDown() }
        assertFalse(changed.await(100, TimeUnit.MILLISECONDS))
        release.countDown()
        worker.join(5000); replacement.join(5000)
        assertFalse(worker.isAlive); assertFalse(replacement.isAlive)
        assertTrue(changed.await(1, TimeUnit.SECONDS))
        assertEquals(BarrierOwnerGate.Result.STALE, gate.submit(old, "old") { error("stale") })
    }
}