package com.tucavr.sync

import java.net.InetAddress
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SharedServerDiscoveryTest {
    private val sender = InetAddress.getByName("192.168.1.23")

    private fun parse(json: String) = SharedServerDiscovery.parseResponse(json.toByteArray(), sender)

    @Test fun acceptsOnlyCompatibleResponsesAndUsesSender() {
        assertEquals("http://192.168.1.23:18765", parse("""{"service":"3dsync","version":1,"port":18765,"host":"evil.example"}"""))
        assertNull(parse("""{"service":"other","version":1,"port":18765}"""))
        assertNull(parse("""{"service":"3dsync","version":2,"port":18765}"""))
        assertNull(parse("""{"service":"3dsync","version":1,"port":0}"""))
        assertNull(parse("""{"service":"3dsync","version":1,"port":"18765"}"""))
        assertNull(parse("not json"))
        assertNull(SharedServerDiscovery.parseResponse(ByteArray(1025), sender))
    }
}