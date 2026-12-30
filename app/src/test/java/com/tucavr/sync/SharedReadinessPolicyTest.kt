package com.tucavr.sync

import org.junit.Assert.*
import org.junit.Test

class SharedReadinessPolicyTest {
    @Test fun requiredOnlyForPcAudioPlay() {
        assertEquals(true, SharedReadinessPolicy.requiredForPlay(true, true))
        assertNull(SharedReadinessPolicy.requiredForPlay(false, true))
        assertNull(SharedReadinessPolicy.requiredForPlay(true, false))
        assertNull(SharedReadinessPolicy.requiredForPlay(false, false))
    }
    @Test fun errorsAreActionableAndUnknownErrorsAreNotPresentedAsReadiness() {
        assertTrue(SharedReadinessPolicy.errorMessage("seek_readiness_no_participants")!!.contains("paused"))
        assertTrue(SharedReadinessPolicy.errorMessage("seek_readiness_timeout")!!.contains("timed out"))
        assertNull(SharedReadinessPolicy.errorMessage(null))
        assertNull(SharedReadinessPolicy.errorMessage("unknown"))
    }
}