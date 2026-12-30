package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncProtocolTest {
    private val base = "http://192.168.1.5:8765"

    @Test
    fun unattendedAutoplayRequiresDebugOptInAndValidatedOrigin() {
        assertEquals("$base/media", SyncProtocol.autoPlayUrl(true, true, base, false))
        assertNull(SyncProtocol.autoPlayUrl(false, true, base, false))
        assertNull(SyncProtocol.autoPlayUrl(true, false, base, false))
        assertNull(SyncProtocol.autoPlayUrl(true, true, null, false))
        assertNull(SyncProtocol.autoPlayUrl(true, true, "$base/evil", false))
        assertNull(SyncProtocol.autoPlayUrl(true, true, base, true))
    }

    @Test
    fun acceptsOnlyPlainOriginsWithoutSecretsOrPaths() {
        assertEquals(base, SyncProtocol.baseUrl("$base/"))
        listOf("https://host", "http://u:p@host", "http://host/path", "http://host/?token=x", "http://host:99999")
            .forEach { assertNull(SyncProtocol.baseUrl(it)) }
    }

    @Test
    fun projectsSampleAgeAndHalfRttOnlyWhilePlaying() {
        val body = """{"position":10,"playing":true,"server_time":101,"server_sample_time":100.8,"url":"/media"}"""
        val target = SyncProtocol.parse(base, body, 0.2)!!
        assertEquals(10.3, target.position, 1e-9)
        assertTrue(target.playing)
        assertTrue(target.seekAllowed)
        assertEquals("$base/media", target.mediaUrl)
        assertEquals(10.0, SyncProtocol.parse(base, body.replace("true", "false"), 0.2)!!.position, 1e-9)
    }

    @Test
    fun invalidAudioOrReferenceClockPausesWithoutSeeking() {
        val template = """{"position":10,"playing":true,"server_time":101,"server_sample_time":101,"url":"/media",%s}"""
        for (extra in listOf("\"audio_master\":true,\"audio_clock_valid\":false", "\"reference_clock_valid\":false")) {
            val target = SyncProtocol.parse(base, template.format(extra), 0.1)!!
            assertFalse(target.playing)
            assertFalse(target.seekAllowed)
        }
    }

    @Test
    fun rejectsInvalidAndUntrustedResponses() {
        val valid = """{"position":10,"playing":true,"server_time":101,"server_sample_time":101,"url":"/media"}"""
        for (body in listOf(valid.replace("/media", "http://evil/"), valid.replace("true", "1"), valid.replace("101,\"url\"", "110,\"url\""), "{}")) {
            assertNull(SyncProtocol.parse(base, body, 0.1))
        }
        assertNull(SyncProtocol.parse(base, valid, 2.1))
    }
}