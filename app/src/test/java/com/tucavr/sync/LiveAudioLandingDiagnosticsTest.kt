package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class LiveAudioLandingDiagnosticsTest {
    @Test fun landingTransitionsAreLoggedOnceWithoutCredentials() {
        val events = mutableListOf<String>()
        val diagnostics = LiveAudioLandingDiagnostics { events.add(it) }

        diagnostics.barrier("landing", 12, 4, 0.0, "ACCEPTED", true, -1.0, 3)
        diagnostics.barrier("landing", 12, 4, 0.0, "ACCEPTED", true, -1.0, 3)
        diagnostics.barrier("landing", 12, 4, 0.0, "ACCEPTED", true, -1.0, 11)
        diagnostics.barrier("landing", 12, 4, 0.0, "ACCEPTED", true, 0.05, 31)

        assertEquals(3, events.size)
        assertTrue(events.first().contains("submit=ACCEPTED request=true landed=-1.0 landing_status=3"))
        assertTrue(events[1].contains("landing_status=11"))
        assertTrue(events.last().contains("landed=0.05 landing_status=31"))
        assertTrue(events.all { !it.contains("token") && !it.contains("secret") })
    }

    @Test fun missingBarrierAndSessionErrorsAreVisibleButDeduplicated() {
        val events = mutableListOf<String>()
        val diagnostics = LiveAudioLandingDiagnostics { events.add(it) }

        diagnostics.missingBarrier("landing", 7)
        diagnostics.missingBarrier("landing", 7)
        diagnostics.response("readiness_landing", false, 401, "HttpError")
        diagnostics.response("readiness_landing", false, 401, "HttpError")
        diagnostics.sessionFailure(401, "HttpError")
        diagnostics.sessionFailure(401, "HttpError")

        assertEquals(3, events.size)
        assertEquals("live bootstrap barrier absent phase=landing revision=7", events[0])
        assertEquals("live bootstrap readiness_landing accepted=false http=401 error=HttpError", events[1])
        assertEquals("live route session poll failed http=401 error=HttpError", events[2])
    }
}
