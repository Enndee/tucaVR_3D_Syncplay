package com.tucavr.sync

import org.junit.Assert.*
import org.junit.Test
import org.junit.Rule
import org.junit.rules.TemporaryFolder
import java.io.File

class DebugSharedAutoJoinTest {
    @get:Rule val temp = TemporaryFolder()
    private val valid = """{"origin":"http://host:1234","allow_http":true,"media_id":"id_12","mode":"preloaded"}"""

    @Test fun consumesOnceAndRedacts() {
        val file = File(temp.root, DebugSharedAutoJoin.FILE_NAME)
        file.writeText(valid)
        val command = DebugSharedAutoJoin.consume(temp.root)!!
        assertEquals("id_12", command.mediaId)
        assertEquals("Command(redacted)", command.toString())
        assertNull(DebugSharedAutoJoin.consume(temp.root))
        assertFalse(file.exists())
    }

    @Test fun malformedCommandsAreConsumedAndRejected() {
        for (text in listOf(valid.replace("preloaded", "streaming"), valid.replace("id_12", "../bad"),
            valid.replace("true", "\"true\""), valid.dropLast(1) + ",\"extra\":1}", "x".repeat(4097))) {
            File(temp.root, DebugSharedAutoJoin.FILE_NAME).writeText(text)
            assertThrows(Exception::class.java) { DebugSharedAutoJoin.consume(temp.root) }
            assertNull(DebugSharedAutoJoin.consume(temp.root))
        }
    }

    @Test fun bindsExactMediaAndPreloadMode() {
        val command = DebugSharedAutoJoin.parse(valid)
        val state = SharedServerClient.Session("id_12", 0.0, false, 1, false, true, null, preloadRequired = true)
        assertTrue(command.matches(state))
        assertTrue(command.matchesInitialPausedSession(state))
        assertTrue(command.matches(state.copy(playing = true)))
        assertFalse(command.matches(state.copy(mediaId = "other")))
        assertFalse(command.matches(state.copy(preloadRequired = false)))
        assertFalse(command.matches(state.copy(audioEnabled = true)))
        val liveRoute = state.copy(
            questAudio = SharedServerClient.QuestAudioId(1, "session"),
            questAudioPhase = "landing",
            questAudioMode = "live_pcm_51_v1",
            questAudioParticipant = true,
        )
        assertTrue(command.matches(liveRoute))
        assertTrue(command.matches(liveRoute.copy(playing = true, questAudioPhase = "playing")))
        assertFalse(command.matches(liveRoute.copy(questAudioParticipant = false)))
        assertFalse(command.matches(liveRoute.copy(questAudioMode = "silent_capture_v1")))
        assertFalse(command.matchesInitialPausedSession(state.copy(playing = true)))
        assertFalse(command.matchesInitialPausedSession(liveRoute))
        assertFalse(command.matches(state.copy(questAudioLifecycle =
            SharedServerClient.QuestAudioLifecycle("revoking", true, false))))
        assertFalse(command.matches(state.copy(questAudioLifecycle =
            SharedServerClient.QuestAudioLifecycle("quarantined", false, true))))
    }

    @Test fun automaticRecoveryIsLimitedToPausedDebugPreloadAfterUnauthorized() {
        val command = DebugSharedAutoJoin.parse(valid)
        fun allowed(debug: Boolean = true, status: Int? = 401, preload: Boolean = true,
                    playing: Boolean = false, route: Boolean = false, backoff: Boolean = true) =
            DebugSharedAutoJoin.mayRecoverAfterUnauthorized(
                debug, command, status, preload, playing, route, backoff)

        assertTrue(allowed())
        assertFalse(allowed(debug = false))
        assertFalse(allowed(status = 403))
        assertFalse(allowed(preload = false))
        assertFalse(allowed(playing = true))
        assertFalse(allowed(route = true))
        assertFalse(allowed(backoff = false))
        assertFalse(DebugSharedAutoJoin.mayRecoverAfterUnauthorized(
            true, null, 401, true, false, false, true))
    }
}
