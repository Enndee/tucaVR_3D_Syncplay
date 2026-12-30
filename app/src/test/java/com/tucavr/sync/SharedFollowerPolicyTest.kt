package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SharedFollowerPolicyTest {
    @Test fun joinsAndChangesOnlyOnAuthoritativeMedia() {
        val p = SharedFollowerPolicy
        assertEquals(SharedFollowerPolicy.Action.WAIT, p.decide(null, null, false))
        assertEquals(SharedFollowerPolicy.Action.OPEN, p.decide(null, "film-a", false))
        assertEquals(SharedFollowerPolicy.Action.APPLY, p.decide("film-a", "film-a", true))
        assertEquals(SharedFollowerPolicy.Action.OPEN, p.decide("film-a", "film-b", true))
        assertEquals(SharedFollowerPolicy.Action.PAUSE, p.decide("film-a", null, true))
        assertEquals(SharedFollowerPolicy.Action.OPEN, p.decide("film-a", "film-a", false))
    }

    @Test fun selectionReattachesAfterCloseWithoutReplacingNewConnection() {
        val p = SharedFollowerPolicy
        // Poll may already have detached, or may still be in flight when selection completes.
        assertTrue(p.rejoinAfterSelection(false, false, false, false))
        assertTrue(p.rejoinAfterSelection(true, true, true, true))
        assertTrue(p.rejoinAfterSelection(true, true, false, false))
        assertFalse(p.rejoinAfterSelection(true, true, true, false))
        assertFalse(p.rejoinAfterSelection(false, true, false, true))
    }
}