package com.tucavr.sync

/** Fences an in-flight attach response from a lease that was cancelled or replaced. */
internal class SilentAttachFence {
    internal class Ticket internal constructor(
        internal val generation: Long,
        internal val lease: Any,
    )

    private var generation = 0L
    private var lease: Any? = null

    @Synchronized
    fun begin(lease: Any): Ticket {
        generation += 1
        this.lease = lease
        return Ticket(generation, lease)
    }

    @Synchronized
    fun invalidate() {
        generation += 1
        lease = null
    }

    /** Run completion atomically with respect to invalidation/replacement. */
    @Synchronized
    fun complete(ticket: Ticket, onCurrent: () -> Unit): Boolean {
        if (generation != ticket.generation || lease !== ticket.lease) return false
        onCurrent()
        return true
    }
}