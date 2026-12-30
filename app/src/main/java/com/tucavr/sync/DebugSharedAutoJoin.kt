package com.tucavr.sync

import org.json.JSONObject
import java.io.File

/** Debug-only, one-shot command supplied through the app's private files directory. */
internal object DebugSharedAutoJoin {
    const val FILE_NAME = "shared_autojoin.json"
    data class Command(val origin: String, val allowHttp: Boolean, val mediaId: String) {
        override fun toString() = "Command(redacted)"
        fun matches(session: SharedServerClient.Session) =
            session.mediaId == mediaId && session.preloadRequired && !session.audioEnabled &&
                (when {
                    session.questAudio == null -> session.questAudioMode == null
                    session.questAudioMode == "live_pcm_51_v1" -> session.questAudioParticipant
                    else -> false
                }) &&
                (session.questAudioLifecycle?.let {
                    it.phase == "idle" && !it.teardownPending && !it.poisoned
                } != false)

        /** Allow brief in-flight route teardown during polling instead of permanently disconnecting. */
        fun matchesDuringSession(session: SharedServerClient.Session) =
            session.mediaId == mediaId && session.preloadRequired && !session.audioEnabled &&
                (when {
                    session.questAudio == null -> session.questAudioMode == null
                    session.questAudioMode == "live_pcm_51_v1" -> session.questAudioParticipant
                    else -> false
                }) &&
                (session.questAudioLifecycle?.let {
                    !it.poisoned && (it.phase == "idle" || it.teardownPending)
                } != false)

        fun matchesInitialPausedSession(session: SharedServerClient.Session) =
            matches(session) && !session.playing && session.questAudio == null

        fun joinBoundPausedSession(): SharedServerClient {
            val client = SharedServerClient.join(origin, "tucaVR Quest", allowHttp)
            try {
                check(matchesInitialPausedSession(client.session())) { "server session is not the bound paused session" }
                return client
            } catch (failure: Exception) {
                runCatching { client.leave() }
                throw failure
            }
        }
    }

    fun mayRecoverAfterUnauthorized(
        debugBuild: Boolean,
        command: Command?,
        httpStatus: Int?,
        preloadMode: Boolean,
        locallyPlaying: Boolean,
        routeActive: Boolean,
        backoffElapsed: Boolean,
    ): Boolean = debugBuild && command != null && httpStatus == 401 && preloadMode &&
        !locallyPlaying && !routeActive && backoffElapsed

    fun parse(text: String): Command {
        require(text.length <= 4096)
        val json = JSONObject(text)
        require(json.length() == 4 && json.get("mode") == "preloaded")
        val origin = json.get("origin") as? String ?: error("invalid origin")
        val allowHttp = json.get("allow_http") as? Boolean ?: error("invalid consent")
        val mediaId = json.get("media_id") as? String ?: error("invalid media")
        require(Regex("[A-Za-z0-9_-]{1,256}").matches(mediaId))
        return Command(origin, allowHttp, mediaId)
    }

    fun consume(dir: File): Command? {
        val input = File(dir, FILE_NAME)
        if (!input.exists()) return null
        // Host publishes by atomic rename only when the app is stopped.
        val claimed = File(dir, "$FILE_NAME.claimed")
        require(!claimed.exists() && input.renameTo(claimed))
        try {
            require(claimed.length() in 1..4096)
            return parse(claimed.readText(Charsets.UTF_8))
        } finally {
            claimed.delete()
        }
    }
}
