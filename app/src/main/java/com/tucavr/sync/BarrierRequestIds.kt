package com.tucavr.sync

/** IDs are never reused, even after an Activity or playback session is recreated. */
internal class BarrierRequestIdAllocator {
    private var next = 1L

    @Synchronized
    fun allocate(): Long? {
        if (next > 65_536L) return null
        return next++
    }
}

/** Matches the native process-lifetime limit on distinct barrier submissions. */
internal class BarrierOwnerGate {
    class Owner internal constructor()
    class Session internal constructor()
    class Ticket internal constructor(internal val id: Long)
    enum class Result { ACCEPTED, RETRY, TERMINAL, STALE }

    private val allocator = BarrierRequestIdAllocator()
    private var owner: Owner? = null
    private var session: Session? = null
    private var revision = -1L
    private var barrier: Any? = null
    private var ticket: Ticket? = null
    private var terminal = false
    private var accepted = false

    @Synchronized fun newOwner(): Owner = Owner().also {
        owner = it; session = null; ticket = null
    }

    @Synchronized fun closeOwner(value: Owner) {
        if (owner === value) { owner = null; session = null; ticket = null }
    }

    @Synchronized fun startSession(value: Owner): Session? {
        if (owner !== value) return null
        return Session().also { session = it; revision = -1L; barrier = null; ticket = null; terminal = false; accepted = false }
    }

    @Synchronized fun closeSession(value: Session) {
        if (session === value) { session = null; ticket = null }
    }

    // Reject older snapshots. A changed barrier at the same revision is ambiguous:
    // fail closed instead of allowing a delayed snapshot to replace it.
    @Synchronized fun observe(value: Session, version: Long, current: Any?): Boolean {
        if (session !== value || version < revision) return false
        if (version == revision && barrier != current) return false
        if (version > revision) {
            revision = version
            if (barrier != current) { barrier = current; ticket = null; terminal = false; accepted = false }
        }
        return true
    }

    @Synchronized fun current(value: Session): Boolean = session === value

    // Serialize allocation, freshness check and synchronous JNI submission with owner changes.
    @Synchronized fun submit(value: Session, current: Any, call: (Long) -> Int): Result {
        if (session !== value || barrier != current) return Result.STALE
        if (terminal) return Result.TERMINAL
        if (accepted) return Result.ACCEPTED
        val request = ticket ?: Ticket(allocator.allocate() ?: run { terminal = true; return Result.TERMINAL }).also { ticket = it }
        return when (call(request.id)) {
            1 -> { accepted = true; Result.ACCEPTED }
            0 -> Result.RETRY
            else -> { terminal = true; Result.TERMINAL }
        }
    }

    @Synchronized fun requestId(value: Session, current: Any): Long? =
        if (session === value && barrier == current && accepted && !terminal) ticket?.id else null
}

internal object BarrierOwners {
    val gate = BarrierOwnerGate()
}