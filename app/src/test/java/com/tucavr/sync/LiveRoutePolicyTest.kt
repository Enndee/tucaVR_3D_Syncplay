package com.tucavr.sync

import org.junit.Assert.*
import org.junit.Test

class LiveRoutePolicyTest {
    private val routeId = SharedServerClient.QuestAudioId(9, "route-session")
    private val mediaId = "a".repeat(64)

    private fun liveSession(
        ticketGeneration: Long? = 12,
        phase: String? = "await_attach",
        playing: Boolean = false,
    ) = SharedServerClient.Session(
        mediaId = mediaId,
        position = 10.0,
        playing = playing,
        revision = 4,
        audioEnabled = false,
        referenceClockValid = true,
        mediaName = "fixture.mp4",
        preloadRequired = true,
        preloadEpoch = 5,
        preloadReady = true,
        questAudio = routeId,
        questAudioPhase = phase,
        questAudioMode = "live_pcm_51_v1",
        questAudioParticipant = true,
        liveStartTicket = ticketGeneration?.let {
            SharedServerClient.LiveStartTicketInfo(routeId.epoch, routeId.session, it,
                "preparing", "b".repeat(32), null)
        },
    )

    @Test fun armedAckConflictRetriesOnlyForFreshTicketOnSameReadyRoute() {
        assertTrue(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, null, liveSession(ticketGeneration = 12)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, liveSession(ticketGeneration = 12)))
        assertEquals(8, LiveRoutePolicy.armedAcknowledgementRetryBlockReason(
            routeId, mediaId, 5, 12, liveSession(ticketGeneration = 12)))
        assertTrue(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, liveSession(ticketGeneration = null)))
        assertTrue(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, liveSession(ticketGeneration = 13, phase = "playing", playing = true)))
    }

    @Test fun armedAckConflictRetriesWhenTicketWasAbsentInBothSnapshots() {
        val current = liveSession(ticketGeneration = null)
        assertEquals(0, LiveRoutePolicy.armedAcknowledgementRetryBlockReason(
            routeId, mediaId, 5, null, current))
        assertTrue(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, null, current))
    }

    @Test fun secondArmedAckRetryRequiresFreshTicketOnSameReadyRoute() {
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
            routeId, mediaId, 5, null, liveSession(ticketGeneration = null)))
        assertTrue(LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
            routeId, mediaId, 5, null, liveSession(ticketGeneration = 13)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
            routeId, mediaId, 5, 13, liveSession(ticketGeneration = 13)))
        val fresh = liveSession(ticketGeneration = 13)
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
            routeId, mediaId, 5, 12, fresh.copy(questAudioParticipant = false)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
            routeId, mediaId, 5, 12,
            fresh.copy(questAudio = SharedServerClient.QuestAudioId(10, "new-route"))))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
            routeId, mediaId, 5, 12,
            fresh.copy(liveStartTicket = fresh.liveStartTicket!!.copy(phase = "released"))))
    }

    @Test fun armedAckConflictNeverRetriesAcrossChangedLeaseOrUnreadyState() {
        val valid = liveSession(ticketGeneration = 13)
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(questAudio = SharedServerClient.QuestAudioId(10, "new-route"))))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(questAudioParticipant = false)))
        assertEquals(4, LiveRoutePolicy.armedAcknowledgementRetryBlockReason(
            routeId, mediaId, 5, 12, valid.copy(questAudioParticipant = false)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(preloadReady = false)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(preloadEpoch = 6)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(liveStartTicket = valid.liveStartTicket!!.copy(routeEpoch = 10))))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(playing = true)))
        assertFalse(LiveRoutePolicy.canRetryArmedAcknowledgement(
            routeId, mediaId, 5, 12, valid.copy(questAudioPhase = "closed")))
    }

    @Test fun clockDiagnosticPhaseFenceDoesNotChangeCommitPolicy() {
        assertFalse(LiveRoutePolicy.stopClockSampler(null))
        assertFalse(LiveRoutePolicy.stopClockSampler("await_attach"))
        assertTrue(LiveRoutePolicy.stopClockSampler("playing"))
        assertFalse(LiveRoutePolicy.stopClockSampler("closed"))
        assertTrue(LiveRoutePolicy.mayCommit(leader = true, acknowledged = true,
            alreadyCommitted = false, clockSamplerStopped = true))
        assertFalse(LiveRoutePolicy.mayCommit(leader = true, acknowledged = true,
            alreadyCommitted = false, clockSamplerStopped = false))
    }

    @Test fun lossOfAnyBindingOrConsentFailsClosed() {
        assertTrue(LiveRoutePolicy.keep(true, true, true, true))
        assertFalse(LiveRoutePolicy.keep(false, true, true, true))
        assertFalse(LiveRoutePolicy.keep(true, false, true, true))
        assertFalse(LiveRoutePolicy.keep(true, true, false, true))
        assertFalse(LiveRoutePolicy.keep(true, true, true, false))
    }
    @Test fun callbackConfirmationAndLeadershipAreMandatory() {
        assertFalse(LiveRoutePolicy.mayAcknowledge(false, true, true))
        assertFalse(LiveRoutePolicy.mayAcknowledge(true, false, true))
        assertFalse(LiveRoutePolicy.mayAcknowledge(true, true, false))
        assertTrue(LiveRoutePolicy.mayAcknowledge(true, true, true))
        assertFalse(LiveRoutePolicy.mayCommit(false, true, false, true))
        assertFalse(LiveRoutePolicy.mayCommit(true, false, false, true))
        assertFalse(LiveRoutePolicy.mayCommit(true, true, true, true))
        assertTrue(LiveRoutePolicy.mayCommit(true, true, false, true))
    }

    @Test fun liveMuteCanBeAcknowledgedWhilePausedOnlyForPreparingTicket() {
        assertTrue(LiveRoutePolicy.mayAcknowledgeMuted("preparing", false, true, true))
        // The player pauses its Oboe stream; require the bound mute gate, not
        // a callback that cannot run until the scheduled start resumes output.
        assertTrue(LiveRoutePolicy.mayAcknowledgeMuted("preparing", false, true, false))
        assertFalse(LiveRoutePolicy.mayAcknowledgeMuted("preparing", false, false, true))
        assertFalse(LiveRoutePolicy.mayAcknowledgeMuted("preparing", true, true, false))
        assertFalse(LiveRoutePolicy.mayAcknowledgeMuted("scheduled", false, true, true))
        assertFalse(LiveRoutePolicy.mayAcknowledgeMuted(null, false, true, true))
        assertTrue(LiveRoutePolicy.mayAcknowledgeMuted("consumed", true, true, true))
        assertFalse(LiveRoutePolicy.mayAcknowledgeMuted("consumed", true, true, false))
        assertFalse(LiveRoutePolicy.mayAcknowledgeMuted("consumed", true, false, true))
    }

    @Test fun liveSenderPreAttachesOnlyForExactPreparedLeaderMuteGeneration() {
        assertTrue(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = true,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "scheduled", ticketMatchesRoute = true, leader = true,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = false, leader = true,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = false,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = true,
            paused = false, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = true,
            paused = true, nativeMuteArmed = false,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = true,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 11, ticketGeneration = 12, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = true,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = null, alreadyAttached = false))
        assertFalse(LiveRoutePolicy.mayPreAttachLiveSender(
            ticketPhase = "preparing", ticketMatchesRoute = true, leader = true,
            paused = true, nativeMuteArmed = true,
            locallyMutedGeneration = 12, ticketGeneration = 12, alreadyAttached = true))
    }

    @Test fun livePlaybackAuthorizedOnlyForExactReleasedOrConsumedLocalTicket() {
        assertTrue(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "released", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertTrue(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = null, completedGeneration = 3,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = false, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "silent", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "await_attach",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = false, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "scheduled", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 4,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = false, liveQuestSenderAttached = true))
        assertFalse(LiveRoutePolicy.isAuthorizedLivePlayback(
            routeMatches = true, questAudioMode = "live_pcm_51_v1", questAudioPhase = "playing",
            ticketMatchesRoute = true, ticketPhase = "consumed", ticketGeneration = 3,
            scheduledGeneration = 3, completedGeneration = null,
            liveQuestArmed = true, liveQuestSenderAttached = false))
    }

    @Test fun clockSamplerRestartsWhenReturningFromPlaying() {
        assertTrue(LiveRoutePolicy.shouldStartClockSampler(null, samplerActive = false))
        assertTrue(LiveRoutePolicy.shouldStartClockSampler("await_attach", samplerActive = false))
        assertTrue(LiveRoutePolicy.shouldStartClockSampler("closed", samplerActive = false))
        assertFalse(LiveRoutePolicy.shouldStartClockSampler(null, samplerActive = true))
        assertFalse(LiveRoutePolicy.shouldStartClockSampler("playing", samplerActive = false))
        assertFalse(LiveRoutePolicy.shouldStartClockSampler("playing", samplerActive = true))
    }

    @Test fun transientPlayingAckFailureToleranceIsStrictlyBounded() {
        assertTrue(LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
            isIoTransportError = true, isHttpError = false,
            consecutiveFailuresAfterThis = 1, elapsedSinceFirstFailureMs = 0L))
        assertTrue(LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
            isIoTransportError = true, isHttpError = false,
            consecutiveFailuresAfterThis = 2, elapsedSinceFirstFailureMs = 2_000L))
        assertFalse(LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
            isIoTransportError = true, isHttpError = false,
            consecutiveFailuresAfterThis = 3, elapsedSinceFirstFailureMs = 2_000L))
        assertFalse(LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
            isIoTransportError = true, isHttpError = false,
            consecutiveFailuresAfterThis = 1, elapsedSinceFirstFailureMs = 3_500L))
        assertFalse(LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
            isIoTransportError = true, isHttpError = true,
            consecutiveFailuresAfterThis = 1, elapsedSinceFirstFailureMs = 0L))
        assertFalse(LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
            isIoTransportError = false, isHttpError = false,
            consecutiveFailuresAfterThis = 1, elapsedSinceFirstFailureMs = 0L))
    }
}
