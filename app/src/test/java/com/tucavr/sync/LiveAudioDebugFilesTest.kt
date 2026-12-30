package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException

class LiveAudioDebugFilesTest {
    @get:Rule val temporaryFolder = TemporaryFolder()

    private val validClockPolicy = """{
        "max_sample_age_ns": 10000000,
        "max_uncertainty_twice_ns": "1000",
        "max_offset_deviation_twice_ns": "0",
        "max_total_uncertainty_twice_ns": "3000",
        "max_relative_drift_ppb": 100,
        "minimum_local_lead_ns": 100000000,
        "maximum_local_window_width_ns": 2000000
    }"""

    @Test fun liveAudioOptInIsDefaultOffStrictAndRevocable() {
        val filesDir = temporaryFolder.newFolder("app-files")

        assertFalse(LiveAudioDebugFiles.isOptedIn(filesDir))
        assertFalse(LiveAudioDebugFiles.isOptedIn(filesDir, debugBuild = false))
        assertFalse(LiveAudioDebugFiles.setConsent(filesDir, enabled = true, debugBuild = false))
        assertTrue(LiveAudioDebugFiles.setConsent(filesDir, enabled = true))
        assertTrue(LiveAudioDebugFiles.isOptedIn(filesDir))

        File(filesDir, "quest_audio_shared_live.optin").writeText(
            "{\"allow_plaintext_lan\":true,\"allow_live_output\":true,\"allow_plaintext_lan\":false}",
        )
        assertFalse(LiveAudioDebugFiles.isOptedIn(filesDir))
        File(filesDir, "quest_audio_shared_live.optin").writeText(
            "{\"allow_plaintext_lan\":true,\"allow_live_output\":true,\"extra\":true}",
        )
        assertFalse(LiveAudioDebugFiles.isOptedIn(filesDir))
        assertTrue(LiveAudioDebugFiles.setConsent(filesDir, enabled = true))
        assertFalse(LiveAudioDebugFiles.requestStart(filesDir))

        assertTrue(LiveStartClockPolicyStore.install(filesDir, validClockPolicy))
        assertTrue(LiveAudioDebugFiles.requestStart(filesDir))
        assertTrue(File(filesDir, LiveAudioDebugFiles.START_FILE).isFile)
        assertTrue(LiveAudioDebugFiles.revoke(filesDir))
        assertFalse(LiveAudioDebugFiles.isOptedIn(filesDir))
        assertFalse(File(filesDir, LiveAudioDebugFiles.START_FILE).exists())
    }

    @Test fun consentReadFailureFailsClosed() {
        val filesDir = temporaryFolder.newFolder("consent-read-failures")
        assertTrue(LiveAudioDebugFiles.setConsent(filesDir, enabled = true))
        val readFailures =
            listOf(
                IOException("synthetic consent read failure"),
                SecurityException("synthetic consent read denial"),
            )

        for (failure in readFailures) {
            assertFalse(
                LiveAudioDebugFiles.isOptedIn(
                    filesDir,
                    readConsentFile = { throw failure },
                ),
            )
        }
    }

    @Test fun liveAudioAndClockPolicyAreUnavailableInReleaseBuilds() {
        val filesDir = temporaryFolder.newFolder("release-files")
        assertFalse(LiveAudioDebugFiles.setConsent(filesDir, enabled = true, debugBuild = false))
        assertFalse(LiveAudioDebugFiles.isOptedIn(filesDir, debugBuild = false))
        assertFalse(LiveAudioDebugFiles.hasClockPolicy(filesDir, debugBuild = false))
        assertFalse(LiveStartClockPolicyStore.install(filesDir, validClockPolicy, debugBuild = false))
        assertNull(LiveStartClockPolicyStore.load(filesDir, debugBuild = false))
    }

    @Test fun clockPolicyRequiresExactKeysTypesAndValidBounds() {
        assertNotNull(LiveStartClockPolicyStore.parse(validClockPolicy))
        assertNull(
            LiveStartClockPolicyStore.parse(
                validClockPolicy.replace(
                    "\"max_relative_drift_ppb\": 100,",
                    "\"max_relative_drift_ppb\": 100,\n        \"extra\": true,",
                ),
            ),
        )
        assertNull(
            LiveStartClockPolicyStore.parse(
                validClockPolicy.replace(
                    "\"max_sample_age_ns\": 10000000",
                    "\"max_sample_age_ns\": \"10000000\"",
                ),
            ),
        )
        assertNull(
            LiveStartClockPolicyStore.parse(
                validClockPolicy.replace(
                    "\"max_sample_age_ns\": 10000000",
                    "\"max_sample_age_ns\": 10000000,\n        \"max_sample_age_\\u006es\": 5000000",
                ),
            ),
        )
        assertNull(
            LiveStartClockPolicyStore.parse(
                validClockPolicy.replace(
                    "\"max_uncertainty_twice_ns\": \"1000\"",
                    "\"max_uncertainty_twice_ns\": \"-1\"",
                ),
            ),
        )
        assertNull(LiveStartClockPolicyStore.parse(validClockPolicy.replace("100000000", "0")))
        assertNull(LiveStartClockPolicyStore.parse(" ".repeat(2049)))
    }

    @Test fun clockPolicyReadFailureFailsClosed() {
        val filesDir = temporaryFolder.newFolder("read-failure-files")
        assertTrue(LiveStartClockPolicyStore.install(filesDir, validClockPolicy))
        val readFailures =
            listOf(
                IOException("synthetic read failure"),
                SecurityException("synthetic read denial"),
            )

        for (failure in readFailures) {
            val loaded =
                LiveStartClockPolicyStore.load(
                    filesDir,
                    readPolicyFile = { throw failure },
                )
            assertNull(loaded)
        }
    }

    @Test fun invalidPolicyInstallPreservesPreviouslyInstalledPolicy() {
        val filesDir = temporaryFolder.newFolder("policy-files")
        assertTrue(LiveStartClockPolicyStore.install(filesDir, validClockPolicy))

        assertFalse(LiveStartClockPolicyStore.install(filesDir, "{}"))
        assertEquals(
            LiveStartClockPolicyStore.parse(validClockPolicy),
            LiveStartClockPolicyStore.load(filesDir),
        )
        assertTrue(LiveAudioDebugFiles.hasClockPolicy(filesDir))
    }
}
