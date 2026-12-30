package com.tucavr.sync

/** Local decisions only: a positive result is never proof of acoustic silence. */
internal object LiveRoutePolicy {
    /** Clock diagnostics stop once the shared live route enters its commit-capable phase. */
    fun stopClockSampler(phase: String?): Boolean = phase == "playing"

    /** Restart clock diagnostics after returning from active playback to idle/paused prep. */
    fun shouldStartClockSampler(phase: String?, samplerActive: Boolean): Boolean =
        !samplerActive && !stopClockSampler(phase)

    /**
     * Tolerate a bounded burst of transient non-HTTP transport errors on the
     * periodic playing heartbeat without weakening route/mute enforcement.
     * Any HTTP rejection or prolonged outage still fails closed immediately.
     */
    fun shouldTolerateTransientPlayingAckFailure(
        isIoTransportError: Boolean,
        isHttpError: Boolean,
        consecutiveFailuresAfterThis: Int,
        elapsedSinceFirstFailureMs: Long,
        maxConsecutiveFailures: Int = 2,
        maxWindowMs: Long = 3_500L,
    ): Boolean =
        isIoTransportError &&
            !isHttpError &&
            consecutiveFailuresAfterThis in 1..maxConsecutiveFailures &&
            elapsedSinceFirstFailureMs in 0L until maxWindowMs

    fun keep(bindingMatches: Boolean, optedIn: Boolean, preloadReady: Boolean, armed: Boolean) =
        bindingMatches && optedIn && preloadReady && armed

    fun mayAcknowledge(playing: Boolean, armed: Boolean, callbackConfirmed: Boolean) =
        playing && armed && callbackConfirmed

    /**
     * A paused preparing ticket may ACK the generation-bound zeroing gate once
     * it is armed; the Oboe stream is paused, so an output callback cannot be
     * required at this point. Once playback is active, require callback evidence.
     */
    fun mayAcknowledgeMuted(ticketPhase: String?, playing: Boolean, nativeMuteArmed: Boolean,
                            callbackConfirmed: Boolean) =
        nativeMuteArmed &&
            ((ticketPhase == "preparing" && !playing) || (playing && callbackConfirmed))

    /**
     * Only the elected, locally muted source may open the encoded sender while
     * the exact route ticket is preparing. The receiver uses those packets to
     * prime its closed output queue before it releases the paired start.
     */
    fun mayPreAttachLiveSender(
        ticketPhase: String?, ticketMatchesRoute: Boolean, leader: Boolean,
        paused: Boolean, nativeMuteArmed: Boolean,
        locallyMutedGeneration: Long?, ticketGeneration: Long?, alreadyAttached: Boolean,
    ) = ticketPhase == "preparing" && ticketMatchesRoute && leader && paused &&
        nativeMuteArmed && ticketGeneration != null &&
        locallyMutedGeneration == ticketGeneration && !alreadyAttached

    fun mayCommit(leader: Boolean, acknowledged: Boolean, alreadyCommitted: Boolean,
                  clockSamplerStopped: Boolean) =
        leader && acknowledged && !alreadyCommitted && clockSamplerStopped

    /**
     * A live lease may observe state.playing == true only after its exact
     * ticket has been released or consumed for the local scheduled start
     * (either still releasing or already completed), with the mute gate armed
     * and the leader sender pre-attached.
     */
    fun isAuthorizedLivePlayback(
        routeMatches: Boolean,
        questAudioMode: String?,
        questAudioPhase: String?,
        ticketMatchesRoute: Boolean,
        ticketPhase: String?,
        ticketGeneration: Long?,
        scheduledGeneration: Long?,
        completedGeneration: Long?,
        liveQuestArmed: Boolean,
        liveQuestSenderAttached: Boolean,
    ): Boolean =
        routeMatches &&
            questAudioMode == "live_pcm_51_v1" &&
            questAudioPhase == "playing" &&
            ticketMatchesRoute &&
            ticketPhase in setOf("released", "consumed") &&
            ticketGeneration != null &&
            (ticketGeneration == scheduledGeneration || ticketGeneration == completedGeneration) &&
            liveQuestArmed &&
            liveQuestSenderAttached

    /** A 409 may race ticket installation or teardown; bounded retries must stay on the same ready lease. */
    fun armedAcknowledgementRetryBlockReason(
        id: SharedServerClient.QuestAudioId,
        expectedMediaId: String?,
        expectedPreloadEpoch: Long,
        rejectedGeneration: Long?,
        current: SharedServerClient.Session,
    ): Int {
        val phase = current.questAudioPhase
        val ticket = current.liveStartTicket
        return when {
            expectedMediaId == null || current.mediaId != expectedMediaId -> 1
            current.preloadEpoch != expectedPreloadEpoch || !current.preloadRequired || !current.preloadReady -> 2
            current.questAudio != id || current.questAudioMode != "live_pcm_51_v1" -> 3
            !current.questAudioParticipant -> 4
            phase !in setOf("await_attach", "playing") -> 5
            current.playing != (phase == "playing") -> 6
            ticket != null && (ticket.routeEpoch != id.epoch || ticket.routeSession != id.session) -> 7
            ticket != null && ticket.generation == rejectedGeneration -> 8
            else -> 0
        }
    }

    fun canRetryArmedAcknowledgement(
        id: SharedServerClient.QuestAudioId,
        expectedMediaId: String?,
        expectedPreloadEpoch: Long,
        rejectedGeneration: Long?,
        current: SharedServerClient.Session,
    ) = armedAcknowledgementRetryBlockReason(id, expectedMediaId, expectedPreloadEpoch,
        rejectedGeneration, current) == 0

    /** A second retry is valid only after a new, visible ticket generation appears. */
    fun canRetryArmedAcknowledgementWithFreshTicket(
        id: SharedServerClient.QuestAudioId,
        expectedMediaId: String?,
        expectedPreloadEpoch: Long,
        rejectedGeneration: Long?,
        current: SharedServerClient.Session,
    ): Boolean {
        val ticket = current.liveStartTicket ?: return false
        return ticket.generation != rejectedGeneration &&
            ticket.phase in setOf("preparing", "scheduled") &&
            canRetryArmedAcknowledgement(id, expectedMediaId, expectedPreloadEpoch,
                rejectedGeneration, current)
    }
}
