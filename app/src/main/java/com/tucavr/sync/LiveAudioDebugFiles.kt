package com.tucavr.sync

import com.tucavr.BuildConfig
import org.json.JSONObject
import org.json.JSONTokener
import java.io.File
import java.io.IOException
import java.math.BigInteger

/** Platform JSONObject implementations differ on duplicate keys, so reject them before parsing. */
private fun requireUniqueTopLevelObjectKeys(raw: String) {
    val seen = mutableSetOf<String>()
    var objectDepth = 0
    var index = 0
    while (index < raw.length) {
        if (raw[index] == '"') {
            val start = index
            index++
            var escaped = false
            while (index < raw.length) {
                val char = raw[index++]
                when {
                    escaped -> escaped = false
                    char == '\\' -> escaped = true
                    char == '"' -> break
                }
            }
            require(index > start + 1 && raw[index - 1] == '"')
            var next = index
            while (next < raw.length && raw[next].isWhitespace()) next++
            if (objectDepth == 1 && next < raw.length && raw[next] == ':') {
                val key =
                    JSONTokener(raw.substring(start, index)).nextValue() as? String
                        ?: error("invalid JSON object key")
                require(seen.add(key))
            }
            continue
        }
        when (raw[index]) {
            '{' -> objectDepth++
            '}' -> objectDepth--
        }
        index++
    }
}

/** App-private, debug-build-only controls for the experimental shared audio route. */
internal object LiveAudioDebugFiles {
    const val CLOCK_POLICY_FILE = "quest_audio_live_start_clock_policy.json"
    private const val CONSENT_FILE = "quest_audio_shared_live.optin"
    const val START_FILE = "quest_audio_shared_live_start.optin"
    private const val MAX_POLICY_BYTES = 2048L
    private const val MAX_CONSENT_BYTES = 512L

    private val consentPayload: String
        get() =
            JSONObject()
                .put("allow_plaintext_lan", true)
                .put("allow_live_output", true)
                .toString()

    fun isOptedIn(
        filesDir: File,
        debugBuild: Boolean = BuildConfig.DEBUG,
        readConsentFile: (File) -> String = { it.readText(Charsets.UTF_8) },
    ): Boolean {
        if (!debugBuild) return false
        val file = File(filesDir, CONSENT_FILE)
        return runCatching {
            if (!file.isFile || file.length() !in 1..MAX_CONSENT_BYTES) {
                false
            } else {
                val raw = readConsentFile(file)
                requireUniqueTopLevelObjectKeys(raw)
                val json = JSONObject(raw)
                val keys = mutableSetOf<String>()
                val iterator = json.keys()
                while (iterator.hasNext()) keys += iterator.next()
                keys == setOf("allow_plaintext_lan", "allow_live_output") &&
                    json.opt("allow_plaintext_lan") == true &&
                    json.opt("allow_live_output") == true
            }
        }.getOrDefault(false)
    }

    fun setConsent(
        filesDir: File,
        enabled: Boolean,
        debugBuild: Boolean = BuildConfig.DEBUG,
    ): Boolean {
        if (!debugBuild) return false
        if (!enabled) return revoke(filesDir, debugBuild)
        return writeAtomically(File(filesDir, CONSENT_FILE), consentPayload)
    }

    fun requestStart(
        filesDir: File,
        debugBuild: Boolean = BuildConfig.DEBUG,
    ): Boolean {
        if (!debugBuild || !isOptedIn(filesDir, debugBuild)) return false
        if (LiveStartClockPolicyStore.load(filesDir, debugBuild) == null) return false
        return writeAtomically(File(filesDir, START_FILE), consentPayload)
    }

    fun revoke(
        filesDir: File,
        debugBuild: Boolean = BuildConfig.DEBUG,
    ): Boolean {
        if (!debugBuild) return false
        var removed = true
        for (name in arrayOf(CONSENT_FILE, START_FILE)) {
            val file = File(filesDir, name)
            if (file.exists() && !file.delete()) removed = false
        }
        return removed
    }

    fun hasClockPolicy(
        filesDir: File,
        debugBuild: Boolean = BuildConfig.DEBUG,
    ): Boolean = LiveStartClockPolicyStore.load(filesDir, debugBuild) != null

    private fun writeAtomically(
        target: File,
        text: String,
    ): Boolean {
        val directory = target.parentFile ?: return false
        if (!directory.exists() && !directory.mkdirs()) return false
        val temp = File(directory, target.name + ".tmp")
        val backup = File(directory, target.name + ".previous")
        return runCatching {
            if (temp.exists() && !temp.delete()) return false
            if (backup.exists() && !backup.delete()) return false
            temp.writeText(text, Charsets.UTF_8)
            val hadTarget = target.exists()
            if (hadTarget && !target.renameTo(backup)) {
                temp.delete()
                return false
            }
            if (!temp.renameTo(target)) {
                if (hadTarget) backup.renameTo(target)
                temp.delete()
                return false
            }
            if (backup.exists()) backup.delete()
            true
        }.getOrDefault(false)
    }
}

internal object LiveStartClockPolicyStore {
    private val expectedKeys =
        setOf(
            "max_sample_age_ns",
            "max_uncertainty_twice_ns",
            "max_offset_deviation_twice_ns",
            "max_total_uncertainty_twice_ns",
            "max_relative_drift_ppb",
            "minimum_local_lead_ns",
            "maximum_local_window_width_ns",
        )

    fun load(
        filesDir: File,
        debugBuild: Boolean = BuildConfig.DEBUG,
        readPolicyFile: (File) -> String = { it.readText(Charsets.UTF_8) },
    ): SharedServerClient.LiveStartClockPolicy? {
        if (!debugBuild) return null
        val file = File(filesDir, LiveAudioDebugFiles.CLOCK_POLICY_FILE)
        return try {
            if (!file.isFile || file.length() !in 1..2048) return null
            parse(readPolicyFile(file))
        } catch (_: IOException) {
            null
        } catch (_: SecurityException) {
            null
        }
    }

    fun install(
        filesDir: File,
        raw: String,
        debugBuild: Boolean = BuildConfig.DEBUG,
    ): Boolean {
        if (!debugBuild || raw.toByteArray(Charsets.UTF_8).size !in 1..2048 || parse(raw) == null) return false
        val target = File(filesDir, LiveAudioDebugFiles.CLOCK_POLICY_FILE)
        val directory = target.parentFile ?: return false
        if (!directory.exists() && !directory.mkdirs()) return false
        val temp = File(directory, target.name + ".tmp")
        val backup = File(directory, target.name + ".previous")
        return runCatching {
            if (temp.exists() && !temp.delete()) return false
            if (backup.exists() && !backup.delete()) return false
            temp.writeText(raw, Charsets.UTF_8)
            val hadTarget = target.exists()
            if (hadTarget && !target.renameTo(backup)) {
                temp.delete()
                return false
            }
            if (!temp.renameTo(target)) {
                if (hadTarget) backup.renameTo(target)
                temp.delete()
                return false
            }
            val verified = load(filesDir, debugBuild) != null
            if (!verified) {
                target.delete()
                if (hadTarget) backup.renameTo(target)
                return false
            }
            if (backup.exists()) backup.delete()
            true
        }.getOrDefault(false)
    }

    fun parse(raw: String): SharedServerClient.LiveStartClockPolicy? =
        runCatching {
            require(raw.toByteArray(Charsets.UTF_8).size in 1..2048)
            requireUniqueTopLevelObjectKeys(raw)
            val json = JSONObject(raw)
            val keys = mutableSetOf<String>()
            val iterator = json.keys()
            while (iterator.hasNext()) keys += iterator.next()
            require(keys == expectedKeys)

            fun exactLong(name: String): Long {
                val value = json.get(name)
                require(value is Int || value is Long)
                return (value as Number).toLong()
            }

            fun exactBigInteger(name: String): BigInteger {
                val value = json.getString(name)
                require(value.length in 1..40 && Regex("0|[1-9][0-9]*").matches(value))
                return BigInteger(value)
            }

            SharedServerClient.LiveStartClockPolicy(
                maxSampleAgeNs = exactLong("max_sample_age_ns"),
                maxUncertaintyTwiceNs = exactBigInteger("max_uncertainty_twice_ns"),
                maxOffsetDeviationTwiceNs = exactBigInteger("max_offset_deviation_twice_ns"),
                maxTotalUncertaintyTwiceNs = exactBigInteger("max_total_uncertainty_twice_ns"),
                maxRelativeDriftPpb = exactLong("max_relative_drift_ppb"),
                minimumLocalLeadNs = exactLong("minimum_local_lead_ns"),
                maximumLocalWindowWidthNs = exactLong("maximum_local_window_width_ns"),
            )
        }.getOrNull()
}
