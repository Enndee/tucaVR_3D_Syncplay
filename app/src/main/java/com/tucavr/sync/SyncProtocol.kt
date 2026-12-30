package com.tucavr.sync

import org.json.JSONObject
import java.net.URI

/** Parsing and timing policy for the unauthenticated Windows /state protocol. */
internal object SyncProtocol {
    data class Target(val mediaUrl: String, val position: Double, val playing: Boolean, val seekAllowed: Boolean)

    // Only the validated sync origin can determine the unattended playback source.
    fun autoPlayUrl(debuggable: Boolean, requested: Boolean, base: String?, hasVideoPath: Boolean): String? =
        if (debuggable && requested && !hasVideoPath && base != null && baseUrl(base) == base) "$base/media" else null

    fun baseUrl(raw: String): String? =
        try {
            val uri = URI(raw)
            if (uri.scheme != "http" || uri.host.isNullOrBlank() || uri.userInfo != null ||
                uri.query != null || uri.fragment != null || (uri.port != -1 && uri.port !in 1..65535) ||
                (uri.path != "" && uri.path != "/")
            ) {
                null
            } else {
                "http://${uri.rawAuthority}"
            }
        } catch (_: Exception) {
            null
        }

    fun parse(base: String, body: String, rttSeconds: Double): Target? {
        return try {
            val json = JSONObject(body)
            val position = json.get("position") as? Number ?: return null
            val playing = json.get("playing") as? Boolean ?: return null
            val serverTime = (json.get("server_time") as? Number)?.toDouble() ?: return null
            val sampleTime = (json.get("server_sample_time") as? Number)?.toDouble() ?: return null
            val pos = position.toDouble()
            for (key in listOf("audio_master", "audio_clock_valid", "reference_clock_valid")) {
                if (json.has(key) && json.get(key) !is Boolean) return null
            }
            if (!pos.isFinite() || pos < 0 || pos >= 1e9 || !serverTime.isFinite() ||
                !sampleTime.isFinite() || !rttSeconds.isFinite() || rttSeconds !in 0.0..2.0 ||
                json.getString("url") != "/media"
            ) return null

            // An invalid audio/reference clock must never drive seeks or resume.
            val invalidClock =
                (json.optBoolean("audio_master", false) && !json.optBoolean("audio_clock_valid", false)) ||
                    (json.has("reference_clock_valid") && !json.optBoolean("reference_clock_valid", false))
            if (invalidClock) {
                Target("$base/media", pos, false, false)
            } else {
                if (serverTime - sampleTime !in 0.0..2.0) return null
                val projected = pos + if (playing) serverTime - sampleTime + rttSeconds / 2 else 0.0
                if (!projected.isFinite() || projected >= 1e9) null else Target("$base/media", projected, playing, true)
            }
        } catch (_: Exception) {
            null
        }
    }
}