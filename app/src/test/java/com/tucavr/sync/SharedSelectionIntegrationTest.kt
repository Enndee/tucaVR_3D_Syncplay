package com.tucavr.sync

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import java.util.Collections
import java.math.BigInteger
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** Exercises the actual JSON/HTTP client, not a source-text approximation. */
class SharedSelectionIntegrationTest {
    @Test fun scheduledStartWindowsRemainInEachClientClockDomain() {
        val clientA = "a".repeat(32)
        val clientB = "b".repeat(32)
        val server = "f".repeat(32)
        val estimateA = SharedServerClient.ClockExchange(
            clientA, 100, server, 210, 214, 150).estimate()
        val estimateB = SharedServerClient.ClockExchange(
            clientB, 200, server, 330, 334, 250).estimate()
        val samplesA = SharedServerClient.ClockEstimateWindow(4)
        val samplesB = SharedServerClient.ClockEstimateWindow(4)
        samplesA.replaceRoster(listOf(estimateA, estimateB))
        samplesB.replaceRoster(listOf(estimateA, estimateB))
        val policy = SharedServerClient.LiveStartClockPolicy(
            maxSampleAgeNs = 10_000,
            maxUncertaintyTwiceNs = BigInteger.valueOf(46),
            maxOffsetDeviationTwiceNs = BigInteger.valueOf(1_000),
            maxTotalUncertaintyTwiceNs = BigInteger.valueOf(46),
            maxRelativeDriftPpb = 0,
            minimumLocalLeadNs = 100,
            maximumLocalWindowWidthNs = 46,
        )

        val planA = SharedServerClient.planLiveStartWindow(
            samplesA, clientA, server,
            clientClockOriginNs = -5_000,
            clientNowMonotonicNs = -4_000,
            nowServerNs = 1_000,
            serverDeadlineNs = 10_000,
            policy = policy,
        )!!
        val planB = SharedServerClient.planLiveStartWindow(
            samplesB, clientB, server,
            clientClockOriginNs = 3_000_000_000,
            clientNowMonotonicNs = 3_000_001_000,
            nowServerNs = 1_000,
            serverDeadlineNs = 10_000,
            policy = policy,
        )!!

        assertEquals(clientA, planA.clientClockId)
        assertEquals(clientB, planB.clientClockId)
        assertEquals(10_000L, planA.serverDeadlineNs)
        assertEquals(10_000L, planB.serverDeadlineNs)
        assertEquals(9_890L, planA.earliestLocalNs - (-5_000L))
        assertEquals(9_913L, planA.preferredLocalNs - (-5_000L))
        assertEquals(9_936L, planA.latestLocalNs - (-5_000L))
        assertEquals(9_870L, planB.earliestLocalNs - 3_000_000_000L)
        assertEquals(9_893L, planB.preferredLocalNs - 3_000_000_000L)
        assertEquals(9_916L, planB.latestLocalNs - 3_000_000_000L)
    }

    @Test fun clockExchangeUsesOneStableClientDomainAndAuthenticatedFourTimestampWireShape() {
        val requests = Collections.synchronizedList(mutableListOf<JSONObject>())
        val serverIds = Collections.synchronizedList(mutableListOf<String>())
        val windowA = SharedServerClient.ClockEstimateWindow(capacity = 4)
        val windowB = SharedServerClient.ClockEstimateWindow(capacity = 4)
        val server = ServerSocket(0, 4, InetAddress.getByName("127.0.0.1"))
        server.soTimeout = 5000
        val executor = Executors.newSingleThreadExecutor()
        val handler = executor.submit {
            repeat(12) { index ->
                server.accept().use { socket ->
                    socket.soTimeout = 5000
                    val input = socket.getInputStream().buffered()
                    fun readLine(): String {
                        val bytes = java.io.ByteArrayOutputStream()
                        while (true) {
                            val byte = input.read()
                            check(byte >= 0 && bytes.size() < 8192) { "Incomplete HTTP headers" }
                            if (byte == 10) return bytes.toString("US-ASCII").trimEnd('\r')
                            bytes.write(byte)
                        }
                    }
                    val requestLine = readLine()
                    val headers = mutableMapOf<String, String>()
                    while (true) {
                        val line = readLine()
                        if (line.isEmpty()) break
                        val separator = line.indexOf(':')
                        check(separator > 0)
                        headers[line.substring(0, separator).lowercase()] = line.substring(separator + 1).trim()
                    }
                    val length = headers["content-length"]?.toInt() ?: 0
                    require(length in 0..65536)
                    val bytes = ByteArray(length)
                    var count = 0
                    while (count < length) {
                        val n = input.read(bytes, count, length - count)
                        check(n > 0) { "Incomplete HTTP body" }
                        count += n
                    }
                    val body = if (length == 0) JSONObject() else JSONObject(String(bytes, Charsets.UTF_8))
                    var status = 200
                    val response = if (index < 2) {
                        check(requestLine.startsWith("POST /api/v1/join "))
                        JSONObject().put("token", "test-token")
                    } else when {
                        index in 2..9 && (index - 2) % 2 == 0 -> {
                        check(requestLine.startsWith("POST /api/v1/clock/exchange "))
                        check(headers["authorization"] == "Bearer test-token")
                        check(body.length() == 2)
                        val clientClockId = body.getString("client_clock_id")
                        check(Regex("[0-9a-f]{32}").matches(clientClockId))
                        val clientSendNs = body.getLong("client_send_ns")
                        check(clientSendNs >= 0)
                        requests.add(body)
                        val serverClockId = "f".repeat(32)
                        serverIds.add(serverClockId)
                        JSONObject().put("client_clock_id", clientClockId)
                            .put("client_send_ns", clientSendNs)
                            .put("server_clock_id", serverClockId)
                            .put("server_receive_ns", 200L + index)
                            .put("server_send_ns", 204L + index)
                        }
                        index in 2..9 -> {
                            check(requestLine.startsWith("POST /api/v1/clock/receipt "))
                            check(headers["authorization"] == "Bearer test-token")
                            JSONObject().put("accepted", true)
                        }
                        else -> {
                            check(requestLine.startsWith("GET /api/v1/clock/roster "))
                            check(headers["authorization"] == "Bearer test-token")
                            val clientIds = requests.map { it.getString("client_clock_id") }.distinct()
                            if (clientIds.size < 2) {
                                status = 409
                                JSONObject().put("error", "clock_roster_incomplete")
                            } else {
                                val clientA = clientIds[0]
                                val clientB = clientIds[1]
                                JSONObject().put("server_clock_id", "f".repeat(32))
                                    .put("participants", org.json.JSONArray()
                                        .put(JSONObject().put("client_clock_id", clientA)
                                            .put("samples", org.json.JSONArray().put(JSONObject()
                                                .put("client_send_ns", 100).put("server_receive_ns", 210)
                                                .put("server_send_ns", 214).put("client_receive_ns", 150))))
                                        .put(JSONObject().put("client_clock_id", clientB)
                                            .put("samples", org.json.JSONArray().put(JSONObject()
                                                .put("client_send_ns", 200).put("server_receive_ns", 220)
                                                .put("server_send_ns", 224).put("client_receive_ns", 250)))))
                            }
                        }
                    }
                    val payload = response.toString().toByteArray(Charsets.UTF_8)
                    val output = socket.getOutputStream()
                    output.write("HTTP/1.1 $status ${if (status == 200) "OK" else "Conflict"}\r\nContent-Type: application/json\r\nContent-Length: ${payload.size}\r\nConnection: close\r\n\r\n".toByteArray(Charsets.US_ASCII))
                    output.write(payload)
                    output.flush()
                }
            }
        }
        try {
            val clientA = SharedServerClient.join("http://127.0.0.1:${server.localPort}", "Quest A", true)
            val clientB = SharedServerClient.join("http://127.0.0.1:${server.localPort}", "Quest B", true)
            val firstA = clientA.exchangeClock(windowA)
            val secondA = clientA.exchangeClock(windowA)
            val firstB = clientB.exchangeClock(windowB)
            val secondB = clientB.exchangeClock(windowB)
            assertTrue(clientA.refreshClockRoster(windowA))
            assertTrue(clientB.refreshClockRoster(windowB))
            assertEquals(firstA.clientClockId, secondA.clientClockId)
            assertEquals(firstB.clientClockId, secondB.clientClockId)
            assertNotEquals(firstA.clientClockId, firstB.clientClockId)
            assertEquals(firstA.serverClockId, secondA.serverClockId)
            assertEquals(firstA.serverClockId, firstB.serverClockId)
            assertTrue(firstA.clientReceiveNs >= 0)
            assertTrue(secondA.clientReceiveNs >= firstA.clientReceiveNs)
            assertTrue(secondB.clientReceiveNs >= firstB.clientReceiveNs)
            assertEquals(4, requests.size)
            assertEquals(4, serverIds.size)
            assertEquals(1, serverIds.distinct().size)
            // Each headset owns a separate app/window and imports the server roster.
            assertEquals(setOf(firstA.clientClockId, firstB.clientClockId), windowA.snapshot().map { it.clientClockId }.toSet())
            assertEquals(setOf(firstA.clientClockId, firstB.clientClockId), windowB.snapshot().map { it.clientClockId }.toSet())
            val nowServerNs = maxOf(secondA.serverSampleNs, secondB.serverSampleNs, 224L)
            val selectedA = windowA.selectRoster(
                setOf(firstA.clientClockId, firstB.clientClockId), firstA.serverClockId,
                nowServerNs = nowServerNs, maxAgeNs = 1_000_000_000,
                maxUncertaintyTwiceNs = BigInteger.valueOf(Long.MAX_VALUE),
                maxOffsetDeviationTwiceNs = BigInteger.valueOf(Long.MAX_VALUE))
            val selectedB = windowB.selectRoster(
                setOf(firstA.clientClockId, firstB.clientClockId), firstA.serverClockId,
                nowServerNs = nowServerNs, maxAgeNs = 1_000_000_000,
                maxUncertaintyTwiceNs = BigInteger.valueOf(Long.MAX_VALUE),
                maxOffsetDeviationTwiceNs = BigInteger.valueOf(Long.MAX_VALUE))
            assertEquals(setOf(firstA.clientClockId, firstB.clientClockId), selectedA?.keys)
            assertEquals(selectedA, selectedB)
            handler.get(5, TimeUnit.SECONDS)
        } finally {
            server.close()
            executor.shutdownNow()
        }
    }

    @Test fun selectionSendsOneAtomicRevisionCheckedPolicyInBothModes() {
        val requests = Collections.synchronizedList(mutableListOf<JSONObject>())
        val server = ServerSocket(0, 4, InetAddress.getByName("127.0.0.1"))
        server.soTimeout = 5000
        val executor = Executors.newSingleThreadExecutor()
        val handler = executor.submit {
            repeat(3) { index ->
                server.accept().use { socket ->
                    socket.soTimeout = 5000
                    val input = socket.getInputStream().buffered()
                    fun readLine(): String {
                        val bytes = java.io.ByteArrayOutputStream()
                        while (true) {
                            val byte = input.read()
                            check(byte >= 0 && bytes.size() < 8192) { "Incomplete HTTP headers" }
                            if (byte == 10) return bytes.toString("US-ASCII").trimEnd('\r')
                            bytes.write(byte)
                        }
                    }
                    val requestLine = readLine()
                    val headers = mutableMapOf<String, String>()
                    while (true) {
                        val line = readLine()
                        if (line.isEmpty()) break
                        val separator = line.indexOf(':')
                        check(separator > 0)
                        headers[line.substring(0, separator).lowercase()] = line.substring(separator + 1).trim()
                    }
                    val length = headers["content-length"]?.toInt() ?: error("Missing content length")
                    require(length in 0..65536)
                    val bytes = ByteArray(length)
                    var count = 0
                    while (count < length) {
                        val n = input.read(bytes, count, length - count)
                        check(n > 0) { "Incomplete HTTP body" }
                        count += n
                    }
                    val request = JSONObject(String(bytes, Charsets.UTF_8))
                    val response = if (index == 0) {
                        check(requestLine.startsWith("POST /api/v1/join "))
                        JSONObject().put("token", "test-token")
                    } else {
                        check(requestLine.startsWith("POST /api/v1/session "))
                        check(headers["authorization"] == "Bearer test-token")
                        requests.add(request)
                        val preload = request.getBoolean("preload_required")
                        JSONObject().put("media_id", request.getString("media_id"))
                            .put("position", 0).put("playing", request.getBoolean("playing"))
                            .put("revision", request.getLong("expected_revision") + 1)
                            .put("preload_required", preload).put("preload_epoch", if (preload) 1 else 0)
                    }
                    val body = response.toString().toByteArray(Charsets.UTF_8)
                    val output = socket.getOutputStream()
                    output.write("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ${body.size}\r\nConnection: close\r\n\r\n".toByteArray(Charsets.US_ASCII))
                    output.write(body)
                    output.flush()
                }
            }
        }
        try {
            val client = SharedServerClient.join("http://127.0.0.1:${server.localPort}", "Quest", true)
            val state = SharedServerClient.Session(null, 0.0, false, 41, true, true, null)
            val preloaded = client.selectMedia("movie-a", true, state)
            assertTrue(preloaded.preloadRequired)
            assertFalse(preloaded.playing)
            val streaming = client.selectMedia("movie-b", false, preloaded)
            assertFalse(streaming.preloadRequired)
            assertTrue(streaming.playing)
            assertEquals(2, requests.size)
            assertEquals("movie-a", requests[0].getString("media_id"))
            assertEquals(0.0, requests[0].getDouble("position"), 0.0)
            assertEquals(41L, requests[0].getLong("expected_revision"))
            assertTrue(requests[0].getBoolean("preload_required"))
            assertFalse(requests[0].getBoolean("playing"))
            assertEquals("movie-b", requests[1].getString("media_id"))
            assertEquals(42L, requests[1].getLong("expected_revision"))
            assertFalse(requests[1].getBoolean("preload_required"))
            assertTrue(requests[1].getBoolean("playing"))
            handler.get(5, TimeUnit.SECONDS)
        } finally {
            server.close()
            executor.shutdownNow()
        }
    }
}
