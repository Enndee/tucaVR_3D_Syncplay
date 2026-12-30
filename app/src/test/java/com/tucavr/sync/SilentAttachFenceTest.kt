package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class SilentAttachFenceTest {
    @Test fun cancelledAttachCompletionIsRejected() {
        val fence = SilentAttachFence()
        val ticket = fence.begin(Any())
        fence.invalidate()

        var started = false
        val accepted = fence.complete(ticket) { started = true }

        assertFalse(accepted)
        assertFalse(started)
    }

    @Test fun oldAttachCompletionCannotCompleteReplacementLease() {
        val fence = SilentAttachFence()
        val oldTicket = fence.begin(Any())
        val newTicket = fence.begin(Any())
        var started = false

        assertFalse(fence.complete(oldTicket) { started = true })
        assertFalse(started)
        assertTrue(fence.complete(newTicket) { started = true })
        assertTrue(started)
    }

    @Test fun invalidationWaitsForCompletionAndLeavesCancellationAsFinalState() {
        val fence = SilentAttachFence()
        val ticket = fence.begin(Any())
        val completionEntered = CountDownLatch(1)
        val allowCompletion = CountDownLatch(1)
        val completionFinished = AtomicBoolean(false)
        val cancelled = AtomicBoolean(false)

        val completion = Thread {
            fence.complete(ticket) {
                completionEntered.countDown()
                check(allowCompletion.await(2, TimeUnit.SECONDS))
                completionFinished.set(true)
            }
        }
        completion.start()
        assertTrue(completionEntered.await(2, TimeUnit.SECONDS))

        val invalidation = Thread {
            fence.invalidate()
            cancelled.set(true)
        }
        invalidation.start()
        assertFalse(cancelled.get())

        allowCompletion.countDown()
        completion.join(2000)
        invalidation.join(2000)

        assertFalse(completion.isAlive)
        assertFalse(invalidation.isAlive)
        assertTrue(completionFinished.get())
        assertTrue(cancelled.get())
        assertFalse(fence.complete(ticket) { error("stale completion ran") })
        assertEquals(true, cancelled.get())
    }
}