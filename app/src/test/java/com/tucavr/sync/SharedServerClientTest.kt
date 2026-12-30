package com.tucavr.sync

import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Assert.assertFalse
import org.junit.Assert.assertEquals
import org.junit.Test
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

class SharedServerClientTest {
    @Test fun participantStopRequiresExplicitTeardownCompletion() {
        assertTrue(hasQuestAudioTeardownCompletion(org.json.JSONObject("""{"teardown_complete":true}""")))
        assertFalse(hasQuestAudioTeardownCompletion(org.json.JSONObject("""{"cancelled":true}""")))
        assertFalse(hasQuestAudioTeardownCompletion(org.json.JSONObject("""{"teardown_complete":false}""")))
        assertFalse(hasQuestAudioTeardownCompletion(org.json.JSONObject("""{"teardown_complete":"true"}""")))
    }

    @Test fun questReservationHttpDiagnosticsExposeOnlyAllowlistedReasonCategories() {
        val routeNotReady = org.json.JSONObject()
            .put("error", "exact ready two-viewer route required for scheduled start").toString()
        assertEquals("scheduled_route_not_ready", SharedServerClient.safeQuestReservationRejection(
            "/api/v1/quest-audio/reserve-start", 409, routeNotReady))
        assertEquals("other", SharedServerClient.safeQuestReservationRejection(
            "/api/v1/quest-audio/reserve-start", 409,
            "{\"error\":\"private route detail\"}"))
        assertEquals(null, SharedServerClient.safeQuestReservationRejection(
            "/api/v1/session", 409, routeNotReady))
        assertEquals(null, SharedServerClient.safeQuestReservationRejection(
            "/api/v1/quest-audio/reserve-start", 503, routeNotReady))
    }

    @Test fun parsesRouteTeardownLifecycleWithoutTreatingItAsAnActiveLease() {
        val state = org.json.JSONObject("""{"media_id":"m","position":0,"playing":false,"revision":1,
            "quest_audio":{"route_lifecycle":{"phase":"revoking","teardown_pending":true,"poisoned":false}}}""")
        val parsed = SharedServerClient.parseSession(state)
        assertEquals(null, parsed.questAudio)
        assertEquals(null, parsed.questAudioPhase)
        assertEquals("revoking", parsed.questAudioLifecycle?.phase)
        assertTrue(parsed.questAudioLifecycle?.teardownPending == true)
        assertFalse(parsed.questAudioLifecycle?.poisoned == true)

        val invalidPhase = state.getJSONObject("quest_audio").getJSONObject("route_lifecycle")
            .put("phase", "unknown")
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
        invalidPhase.put("phase", "revoking").put("teardown_pending", false)
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
    }

    @Test fun liveStartTicketSeparatesArmingCutoffFromPresentation() {
        val state = org.json.JSONObject("""{"media_id":"m","position":0,"playing":false,"revision":1,
            "preload_required":true,"preload_epoch":2,"quest_audio":{"epoch":3,"session":"s",
            "phase":"await_attach","mode":"live_pcm_51_v1","leader":false,"participant":true,
            "live_start_ticket":{"route_epoch":3,"route_session":"s","generation":7,
            "phase":"scheduled","clock_domain_id":"${"a".repeat(32)}",
            "arming_deadline_monotonic_ns":1000,"deadline_monotonic_ns":2000}}}""")
        val ticketJson = state.getJSONObject("quest_audio").getJSONObject("live_start_ticket")
        val ticket = SharedServerClient.parseSession(state).liveStartTicket!!
        assertEquals(1000L, ticket.armingDeadlineMonotonicNs)
        assertEquals(2000L, ticket.deadlineMonotonicNs)
        assertFalse(ticket.outputCommitted)
        ticketJson.put("output_committed", true)
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
        ticketJson.put("phase", "consumed")
        assertTrue(SharedServerClient.parseSession(state).liveStartTicket!!.outputCommitted)
        ticketJson.put("phase", "scheduled").put("output_committed", false)
        for (invalid in listOf(0, 2000, 2001, true, "1000", 1.5)) {
            ticketJson.put("arming_deadline_monotonic_ns", invalid)
            assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
        }
        ticketJson.remove("arming_deadline_monotonic_ns")
        assertEquals(null, SharedServerClient.parseSession(state).liveStartTicket!!.armingDeadlineMonotonicNs)
        ticketJson.put("route_epoch", 4)
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
        ticketJson.put("route_epoch", 3).put("phase", "preparing")
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
        ticketJson.put("phase", "scheduled").remove("deadline_monotonic_ns")
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
    }

    @Test fun clockExchangeParserBindsClientRequestAndServerMonotonicDomain() {
        val clockId = "a".repeat(32)
        val serverId = "b".repeat(32)
        val response = org.json.JSONObject("""{"client_clock_id":"$clockId","client_send_ns":100,"server_clock_id":"$serverId","server_receive_ns":220,"server_send_ns":224}""")
        val sample = SharedServerClient.parseClockExchange(response, clockId, 100, 150)
        assertEquals(clockId, sample.clientClockId)
        assertEquals(100L, sample.clientSendNs)
        assertEquals(serverId, sample.serverClockId)
        assertEquals(220L, sample.serverReceiveNs)
        assertEquals(224L, sample.serverSendNs)
        assertEquals(150L, sample.clientReceiveNs)

        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockExchange(response, "c".repeat(32), 100, 150)
        }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockExchange(response, clockId, 101, 150)
        }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockExchange(response, clockId, 100, 99)
        }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockExchange(response.put("extra", 1), clockId, 100, 150)
        }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockExchange(response.put("server_send_ns", 219), clockId, 100, 150)
        }
    }

    @Test fun clockExchangeTimestampParserAcceptsIntegralIntAndLongOnly() {
        val client = "a".repeat(32)
        val server = "b".repeat(32)
        val largeTimestamp = 2_147_483_648L
        val large = org.json.JSONObject("""{"client_clock_id":"$client","client_send_ns":$largeTimestamp,"server_clock_id":"$server","server_receive_ns":$largeTimestamp,"server_send_ns":$largeTimestamp,"extra":0}""").apply {
            remove("extra")
        }
        val parsed = SharedServerClient.parseClockExchange(large, client, largeTimestamp, largeTimestamp)
        assertEquals(largeTimestamp, parsed.clientSendNs)
        assertEquals(largeTimestamp, parsed.serverReceiveNs)

        for (badValue in listOf(true, 1.5, "100")) {
            val invalid = org.json.JSONObject().put("client_clock_id", client)
                .put("client_send_ns", badValue).put("server_clock_id", server)
                .put("server_receive_ns", 100).put("server_send_ns", 100)
            assertThrows(IllegalArgumentException::class.java) {
                SharedServerClient.parseClockExchange(invalid, client, 100, 100)
            }
        }
    }

    @Test fun clientClockOriginAllowsNegativeSystemNanoTimeEpochAndKeepsElapsedSamplesMonotonic() {
        val origin = -9_000L
        var now = -8_900L
        val serverClockId = "b".repeat(32)
        var sentBody: org.json.JSONObject? = null
        val connection = object : HttpURLConnection(URL("http://clock.test/api/v1/clock/exchange")) {
            override fun connect() = Unit
            override fun disconnect() = Unit
            override fun usingProxy() = false
            override fun getOutputStream(): java.io.OutputStream = object : java.io.ByteArrayOutputStream() {
                override fun close() {
                    sentBody = org.json.JSONObject(toString(Charsets.UTF_8.name()))
                    super.close()
                }
            }
            override fun getResponseCode(): Int = 200
            override fun getInputStream(): java.io.InputStream {
                val body = sentBody ?: error("clock request body was not written")
                val response = org.json.JSONObject().put("client_clock_id", body.getString("client_clock_id"))
                    .put("client_send_ns", body.getLong("client_send_ns"))
                    .put("server_clock_id", serverClockId)
                    .put("server_receive_ns", 2_100L).put("server_send_ns", 2_104L)
                now = -8_850L
                return response.toString().byteInputStream()
            }
        }
        val exchange = SharedServerClient.requestClockExchange(
            "http://clock.test", "token", "a".repeat(32), origin,
            nowNs = { now }, open = { connection })
        assertEquals(100L, exchange.clientSendNs)
        assertEquals(150L, exchange.clientReceiveNs)
        assertTrue(exchange.clientReceiveNs >= exchange.clientSendNs)
        val parsed = SharedServerClient.parseClockExchange(
            exchange.json, "a".repeat(32), exchange.clientSendNs, exchange.clientReceiveNs)
        assertEquals(serverClockId, parsed.serverClockId)
    }

    @Test fun clockExchangeEstimateUsesFourTimestampsAndKeepsHalfNanosecondOffset() {
        val clock = SharedServerClient.ClockExchange(
            "a".repeat(32), 100, "b".repeat(32), 125, 125, 120)
        val estimate = clock.estimate()
        assertEquals(java.math.BigInteger.valueOf(30), estimate.serverMinusClientOffsetTwiceNs)
        assertEquals(java.math.BigInteger.valueOf(20), estimate.correctedRoundTripNs)
        assertEquals(java.math.BigInteger.valueOf(20), estimate.uncertaintyTwiceNs)
        assertEquals(120L, estimate.clientReceiveNs)
        assertEquals(125L, estimate.serverSampleNs)

        val asymmetric = SharedServerClient.ClockExchange(
            "a".repeat(32), 100, "b".repeat(32), 118, 120, 140).estimate()
        assertEquals(java.math.BigInteger.valueOf(-2), asymmetric.serverMinusClientOffsetTwiceNs)
        assertEquals(java.math.BigInteger.valueOf(38), asymmetric.correctedRoundTripNs)
    }

    @Test fun clockEstimateWindowIsBoundedAndSelectsFreshRosterInServerDomain() {
        val clientA = "a".repeat(32)
        val clientB = "b".repeat(32)
        val server = "c".repeat(32)
        fun exchange(client: String, offsetTwice: Long, uncertainty: Long,
                     serverSampleNs: Long): SharedServerClient.ClockExchange {
            val clientSendNs = serverSampleNs - offsetTwice / 2 - uncertainty / 2
            return SharedServerClient.ClockExchange(
                client, clientSendNs, server, serverSampleNs, serverSampleNs,
                clientSendNs + uncertainty)
        }

        val window = SharedServerClient.ClockEstimateWindow(capacity = 8)
        val aBest = exchange(clientA, 202, 4, 990).estimate()
        // A separate local monotonic epoch must not be compared to client A's.
        val bBest = exchange(clientB, -1_800_000_000_000, 6, 992).estimate()
        listOf(
            exchange(clientA, 200, 8, 980),
            exchange(clientA, 202, 4, 990),
            exchange(clientA, 1_000, 4, 995),
            exchange(clientB, -1_800_000_000_000, 6, 992),
        ).forEach { window.retain(it) }

        val selected = window.selectRoster(
            setOf(clientA, clientB), server, nowServerNs = 1_000, maxAgeNs = 100,
            maxUncertaintyTwiceNs = java.math.BigInteger.TEN,
            maxOffsetDeviationTwiceNs = java.math.BigInteger.TEN)!!
        assertEquals(aBest, selected[clientA])
        assertEquals(bBest, selected[clientB])
        assertEquals(setOf(clientA, clientB), selected.keys)
        assertEquals(null, window.selectRoster(
            setOf(clientA, clientB), server, nowServerNs = 1_100, maxAgeNs = 100,
            maxUncertaintyTwiceNs = java.math.BigInteger.TEN,
            maxOffsetDeviationTwiceNs = java.math.BigInteger.TEN))

        val restartedServerWindow = SharedServerClient.ClockEstimateWindow(capacity = 2)
        restartedServerWindow.retain(exchange(clientA, 200, 4, 990).copy(serverClockId = "d".repeat(32)))
        restartedServerWindow.retain(exchange(clientB, 200, 4, 990).copy(serverClockId = "d".repeat(32)))
        assertEquals(null, restartedServerWindow.selectRoster(
            setOf(clientA, clientB), server, nowServerNs = 1_000, maxAgeNs = 100,
            maxUncertaintyTwiceNs = java.math.BigInteger.TEN,
            maxOffsetDeviationTwiceNs = java.math.BigInteger.TEN))
    }

    @Test fun clockEstimateWindowEvictsOldestAndRejectsInvalidRosterOrQuality() {
        val clientA = "a".repeat(32)
        val clientB = "b".repeat(32)
        val server = "c".repeat(32)
        fun sample(client: String, serverSampleNs: Long) = SharedServerClient.ClockExchange(
            client, serverSampleNs, server, serverSampleNs, serverSampleNs, serverSampleNs)
        val window = SharedServerClient.ClockEstimateWindow(capacity = 2)
        window.retain(sample(clientA, 10))
        window.retain(sample(clientA, 20))
        window.retain(sample(clientB, 30))
        assertEquals(listOf(10L, 20L, 30L), window.snapshot().map { it.serverSampleNs })
        assertEquals(2, window.snapshot().filter { it.clientClockId == clientA }.size)
        window.retain(sample(clientA, 40))
        assertEquals(listOf(20L, 40L), window.snapshot().filter { it.clientClockId == clientA }
            .map { it.serverSampleNs })
        assertEquals(listOf(30L), window.snapshot().filter { it.clientClockId == clientB }
            .map { it.serverSampleNs })
        assertThrows(IllegalArgumentException::class.java) {
            window.selectRoster(emptySet(), server, 30, 10,
                java.math.BigInteger.ZERO, java.math.BigInteger.ZERO)
        }
        assertEquals(setOf(clientA), window.selectRoster(
            setOf(clientA), server, 40, 10,
            java.math.BigInteger.ZERO, java.math.BigInteger.ZERO)?.keys)
        assertEquals(null, window.selectRoster(
            setOf(clientA, clientB), server, 29, 10,
            java.math.BigInteger.ZERO, java.math.BigInteger.ZERO))
        assertThrows(IllegalArgumentException::class.java) {
            window.selectRoster(setOf(clientA, clientB), server, 30, 10,
                java.math.BigInteger.valueOf(-1), java.math.BigInteger.ZERO)
        }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.ClockEstimateWindow(capacity = 0)
        }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.ClockEstimateWindow(capacity = 257)
        }
    }

    @Test fun serverDeadlineCandidateUsesSelectedClientOffsetAndExplicitUncertainty() {
        val client = "a".repeat(32)
        val server = "b".repeat(32)
        val selected = SharedServerClient.ClockExchange(
            client, 100, server, 125, 125, 120).estimate()
        val window = SharedServerClient.ClockEstimateWindow(8)
        window.retain(SharedServerClient.ClockExchange(client, 100, server, 125, 125, 120))
        val candidate = window.selectClient(
            client, server, nowServerNs = 130, maxAgeNs = 20,
            maxUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxOffsetDeviationTwiceNs = java.math.BigInteger.valueOf(10))!!
        assertEquals(selected, candidate)

        val converted = SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, server, serverDeadlineNs = 1_000,
            nowServerNs = 130, maxSampleAgeNs = 20,
            maxTotalUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxRelativeDriftPpb = 0)!!
        assertEquals(975L, converted.earliestNs)
        assertEquals(995L, converted.latestNs)
        val driftBounded = SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, server, serverDeadlineNs = 1_000,
            nowServerNs = 130, maxSampleAgeNs = 20,
            maxTotalUncertaintyTwiceNs = java.math.BigInteger.valueOf(22),
            maxRelativeDriftPpb = 1_000_000)!!
        assertEquals(974L, driftBounded.earliestNs)
        assertEquals(996L, driftBounded.latestNs)
        assertEquals(null, SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, server, serverDeadlineNs = 1_000,
            nowServerNs = 130, maxSampleAgeNs = 20,
            maxTotalUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxRelativeDriftPpb = 1_000_000))
        assertEquals(null, SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, server, 130, 130, 20,
            java.math.BigInteger.valueOf(20), 0))
        assertEquals(null, SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, server, 1_000, 151, 20,
            java.math.BigInteger.valueOf(20), 0))
        assertEquals(null, SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, server, 1_000, 130, 20,
            java.math.BigInteger.valueOf(19), 0))
        assertEquals(null, SharedServerClient.candidateLocalDeadlineWindow(
            candidate, client, "c".repeat(32), 1_000, 130, 20,
            java.math.BigInteger.valueOf(20), 0))
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.candidateLocalDeadlineWindow(
                candidate, client, server, 1_000, 130, 20,
                java.math.BigInteger.valueOf(20), -1)
        }
    }

    @Test fun liveStartPlannerBuildsBoundedWindowInSignedClientMonotonicDomain() {
        val client = "a".repeat(32)
        val server = "b".repeat(32)
        val samples = SharedServerClient.ClockEstimateWindow(8)
        samples.retain(SharedServerClient.ClockExchange(client, 100, server, 125, 125, 120))
        val policy = SharedServerClient.LiveStartClockPolicy(
            maxSampleAgeNs = 875,
            maxUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxOffsetDeviationTwiceNs = java.math.BigInteger.valueOf(10),
            maxTotalUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxRelativeDriftPpb = 0,
            minimumLocalLeadNs = 50,
            maximumLocalWindowWidthNs = 20,
        )

        val planned = SharedServerClient.planLiveStartWindow(
            samples, client, server,
            clientClockOriginNs = -1_000,
            clientNowMonotonicNs = -100,
            nowServerNs = 130,
            serverDeadlineNs = 1_000,
            policy = policy,
        )!!
        assertEquals(client, planned.clientClockId)
        assertEquals(server, planned.serverClockId)
        assertEquals(1_000L, planned.serverDeadlineNs)
        assertEquals(-25L, planned.earliestLocalNs)
        assertEquals(-15L, planned.preferredLocalNs)
        assertEquals(-5L, planned.latestLocalNs)
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.ClientMonotonicDeadlineWindowNs(
                "invalid", server, 1_000, -25, -15, -5)
        }

        // A selected estimate must still be fresh at the future server deadline.
        val staleAtRelease = SharedServerClient.LiveStartClockPolicy(
            maxSampleAgeNs = 874,
            maxUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxOffsetDeviationTwiceNs = java.math.BigInteger.valueOf(10),
            maxTotalUncertaintyTwiceNs = java.math.BigInteger.valueOf(20),
            maxRelativeDriftPpb = 0,
            minimumLocalLeadNs = 50,
            maximumLocalWindowWidthNs = 20,
        )
        assertEquals(null, SharedServerClient.planLiveStartWindow(
            samples, client, server, -1_000, -100, 130, 1_000, staleAtRelease))

        assertEquals(null, SharedServerClient.planLiveStartWindow(
            samples, client, server, -1_000, -30, 130, 1_000, policy))
        val tooWide = policy.copy(maximumLocalWindowWidthNs = 19)
        assertEquals(null, SharedServerClient.planLiveStartWindow(
            samples, client, server, -1_000, -100, 130, 1_000, tooWide))
        val tooUncertain = policy.copy(maxTotalUncertaintyTwiceNs = java.math.BigInteger.valueOf(19))
        assertEquals(null, SharedServerClient.planLiveStartWindow(
            samples, client, server, -1_000, -100, 130, 1_000, tooUncertain))
        assertEquals(null, SharedServerClient.planLiveStartWindow(
            samples, client, "c".repeat(32), -1_000, -100, 130, 1_000, policy))

        // The relative candidate is valid, but adding an arbitrary nanoTime origin would overflow.
        assertEquals(null, SharedServerClient.planLiveStartWindow(
            samples, client, server, Long.MAX_VALUE - 970, Long.MAX_VALUE - 70,
            130, 1_000, policy))
    }

    @Test fun serverClockRosterParserBindsTwoDistinctClientsToOneServerDomain() {
        val clientA = "a".repeat(32)
        val clientB = "b".repeat(32)
        val server = "c".repeat(32)
        fun sample(send: Long, receive: Long) = org.json.JSONObject()
            .put("client_send_ns", send).put("server_receive_ns", send + 20)
            .put("server_send_ns", send + 24).put("client_receive_ns", receive)
        val valid = org.json.JSONObject().put("server_clock_id", server)
            .put("participants", org.json.JSONArray()
                .put(org.json.JSONObject().put("client_clock_id", clientA)
                    .put("samples", org.json.JSONArray().put(sample(100, 150))))
                .put(org.json.JSONObject().put("client_clock_id", clientB)
                    .put("samples", org.json.JSONArray().put(sample(200, 250)))))
        val parsed = SharedServerClient.parseClockRoster(valid)
        assertEquals(setOf(clientA, clientB), parsed.map { it.clientClockId }.toSet())
        assertTrue(parsed.all { it.serverClockId == server })

        val emptyRoster = org.json.JSONObject().put("server_clock_id", server)
            .put("participants", org.json.JSONArray()
                .put(org.json.JSONObject().put("client_clock_id", clientA).put("samples", org.json.JSONArray()))
                .put(org.json.JSONObject().put("client_clock_id", clientB).put("samples", org.json.JSONArray())))
        assertTrue(SharedServerClient.parseClockRoster(emptyRoster, clientA).isEmpty())
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockRoster(emptyRoster, "d".repeat(32))
        }

        val duplicate = org.json.JSONObject().put("server_clock_id", server)
            .put("participants", org.json.JSONArray()
                .put(org.json.JSONObject().put("client_clock_id", clientA).put("samples", org.json.JSONArray()))
                .put(org.json.JSONObject().put("client_clock_id", clientA).put("samples", org.json.JSONArray())))
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseClockRoster(duplicate) }
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseClockRoster(valid.put("unexpected", true))
        }
    }

    @Test fun clockHttpBoundarySamplesSendImmediatelyBeforeWriteAndReceiveAfterBody() {
        val events = mutableListOf<String>()
        val clockId = "a".repeat(32)
        val origin = 1_000L
        var nowCalls = 0
        val connection = object : java.net.HttpURLConnection(java.net.URL("http://localhost/clock")) {
            private var responseStream: java.io.InputStream? = null
            override fun connect() { events.add("connect") }
            override fun disconnect() { events.add("disconnect") }
            override fun usingProxy() = false
            override fun setRequestProperty(key: String, value: String) {
                events.add("header:$key")
                super.setRequestProperty(key, value)
            }
            override fun getOutputStream(): java.io.OutputStream {
                events.add("output-open")
                return object : java.io.ByteArrayOutputStream() {
                    override fun write(b: ByteArray, off: Int, len: Int) {
                        events.add("body-write")
                        super.write(b, off, len)
                    }
                    override fun flush() {
                        super.flush()
                    }
                    override fun close() {
                        super.close()
                        events.add("body-close")
                    }
                }
            }
            override fun getResponseCode(): Int {
                events.add("response-code")
                return 200
            }
            override fun getInputStream(): java.io.InputStream {
                events.add("input-open")
                val json = org.json.JSONObject().put("client_clock_id", clockId)
                    .put("client_send_ns", 100L).put("server_clock_id", "b".repeat(32))
                    .put("server_receive_ns", 210L).put("server_send_ns", 214L)
                    .toString().toByteArray(Charsets.UTF_8)
                return object : java.io.ByteArrayInputStream(json) {
                    override fun read(b: ByteArray, off: Int, len: Int): Int {
                        events.add("body-read")
                        return super.read(b, off, len)
                    }
                    override fun read(): Int {
                        events.add("body-read")
                        return super.read()
                    }
                }.also { responseStream = it }
            }
        }
        val result = SharedServerClient.requestClockExchange(
            "http://localhost", "player-token", clockId, origin,
            nowNs = {
                nowCalls += 1
                events.add("clock-$nowCalls")
                if (nowCalls == 1) 1_100L else 1_150L
            },
            open = {
                events.add("open")
                connection
            })
        assertEquals(100L, result.clientSendNs)
        assertEquals(150L, result.clientReceiveNs)
        assertEquals(2, nowCalls)
        assertTrue(events.indexOf("output-open") < events.indexOf("clock-1"))
        assertTrue(events.indexOf("clock-1") < events.indexOf("body-write"))
        assertTrue(events.indexOf("body-write") < events.indexOf("response-code"))
        assertTrue(events.indexOf("response-code") < events.indexOf("body-read"))
        assertTrue(events.indexOf("body-read") < events.indexOf("clock-2"))
        assertEquals("disconnect", events.last())
    }

    @Test fun stoppingClockFenceDisconnectsBlockedExchangeBeforeItCanBecomeAReceipt() {
        val clockId = "a".repeat(32)
        val enteredResponse = CountDownLatch(1)
        val disconnected = CountDownLatch(1)
        val cancelledResponse = CountDownLatch(1)
        val connectionDisconnects = java.util.concurrent.atomic.AtomicInteger()
        val wasDisconnected = AtomicBoolean(false)
        val connection = object : HttpURLConnection(URL("http://localhost/clock")) {
            override fun connect() = Unit
            override fun usingProxy() = false
            override fun disconnect() {
                connectionDisconnects.incrementAndGet()
                wasDisconnected.set(true)
                disconnected.countDown()
                cancelledResponse.countDown()
            }
            override fun getOutputStream(): java.io.OutputStream = java.io.ByteArrayOutputStream()
            override fun getResponseCode(): Int {
                enteredResponse.countDown()
                check(disconnected.await(2, TimeUnit.SECONDS)) { "clock exchange was not disconnected" }
                return 200
            }
            override fun getInputStream(): java.io.InputStream = java.io.ByteArrayInputStream(
                org.json.JSONObject().put("client_clock_id", clockId)
                    .put("client_send_ns", 100L).put("server_clock_id", "b".repeat(32))
                    .put("server_receive_ns", 210L).put("server_send_ns", 214L)
                    .toString().toByteArray(Charsets.UTF_8))
        }
        val fence = ClockExchangeFence()
        val receiptSubmissions = AtomicInteger()
        val executor = Executors.newSingleThreadExecutor()
        try {
            val pending = executor.submit<Throwable?> {
                try {
                    SharedServerClient.requestClockExchange(
                        "http://localhost", "token", clockId, 0,
                        nowNs = { 100L }, open = { connection }, clockFence = fence)
                    fence.ensureActive()
                    // This stands in for the receipt stage in exchangeClockWithReceipt.
                    receiptSubmissions.incrementAndGet()
                    null
                } catch (error: Throwable) {
                    error
                }
            }
            assertTrue(enteredResponse.await(2, TimeUnit.SECONDS))
            fence.cancel()
            val result = pending.get(2, TimeUnit.SECONDS)
            assertTrue(result is java.util.concurrent.CancellationException)
            assertTrue(wasDisconnected.get())
            assertTrue(cancelledResponse.await(1, TimeUnit.SECONDS))
            assertTrue(connectionDisconnects.get() >= 1)
            assertEquals(0, receiptSubmissions.get())
        } finally {
            fence.cancel()
            executor.shutdownNow()
        }
    }

    @Test fun clockFenceRejectsConnectionOpenedAfterStop() {
        val clockId = "a".repeat(32)
        val disconnected = AtomicBoolean(false)
        val connection = object : HttpURLConnection(URL("http://localhost/clock")) {
            override fun connect() = Unit
            override fun usingProxy() = false
            override fun disconnect() { disconnected.set(true) }
            override fun getOutputStream(): java.io.OutputStream = java.io.ByteArrayOutputStream()
            override fun getResponseCode(): Int = 200.also { }
            override fun getInputStream(): java.io.InputStream = java.io.ByteArrayInputStream(
                org.json.JSONObject().put("client_clock_id", clockId)
                    .put("client_send_ns", 100L).put("server_clock_id", "b".repeat(32))
                    .put("server_receive_ns", 210L).put("server_send_ns", 214L)
                    .toString().toByteArray(Charsets.UTF_8))
        }
        val fence = ClockExchangeFence()
        assertThrows(java.util.concurrent.CancellationException::class.java) {
            SharedServerClient.requestClockExchange(
                "http://localhost", "token", clockId, 0,
                nowNs = { 100L }, open = { fence.cancel(); connection }, clockFence = fence)
        }
        assertTrue(disconnected.get())
    }

    @Test fun silentReservationRequiresAStillValidNativeLanding() {
        assertTrue(SharedFollowerPolicy.matchesSilentLanding(10.0, 10.1))
        assertFalse(SharedFollowerPolicy.matchesSilentLanding(10.0, null))
        assertFalse(SharedFollowerPolicy.matchesSilentLanding(10.0, -1.0))
        assertFalse(SharedFollowerPolicy.matchesSilentLanding(10.0, 12.01))
        assertFalse(SharedFollowerPolicy.matchesSilentLanding(10.0, Double.NaN))
    }
    @Test fun preparationIsOnlyValidForPausedSilentProbeWithoutReservation() {
        val state = org.json.JSONObject("""{"media_id":"m","position":1,"playing":false,"revision":3,"silent_pcm_probe":true,"silent_start_preparing":true}""")
        assertTrue(SharedServerClient.parseSession(state).silentStartPreparing)
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseSession(state.put("scheduled_start_in", 0.5))
        }
        state.remove("scheduled_start_in")
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseSession(state.put("playing", true))
        }
    }
    @Test fun projectsOnlyFreshCommittedSilentPlayback() {
        val state = SharedServerClient.Session("m", 4.0, true, 4, false, true, null,
            silentPcmProbe = true, serverMonotonicSeconds = 100.0)
        assertEquals(4.1875, SharedServerClient.projectCommittedPosition(state, 8.0, 8.125, 8.25)!!, 0.0)
        assertEquals(null, SharedServerClient.projectCommittedPosition(state.copy(playing = false), 8.0, 8.125, 8.25))
        assertEquals(null, SharedServerClient.projectCommittedPosition(state.copy(scheduledStartMonotonicSeconds = 101.0), 8.0, 8.125, 8.25))
        assertEquals(null, SharedServerClient.projectCommittedPosition(state, 8.0, 8.125, 8.5))
        assertEquals(null, SharedServerClient.projectCommittedPosition(state, 8.0, 8.25, 8.25))
    }
    @Test fun boundsStartInLocalClockAndRejectsLateOrSlowSamples() {
        val state = SharedServerClient.Session("m", 0.0, false, 3, false, true, null,
            silentPcmProbe = true, serverMonotonicSeconds = 123.0, scheduledStartMonotonicSeconds = 123.5)
        val window = SharedServerClient.localStartWindow(state, 8.0, 8.125)!!
        assertEquals(8.5, window.earliestSeconds, 0.0)
        assertEquals(8.625, window.latestSeconds, 0.0)
        assertEquals(null, SharedServerClient.localStartWindow(state, 8.0, 8.25))
        assertEquals(null, SharedServerClient.localStartWindow(state, 8.125, 8.0))
        assertEquals(null, SharedServerClient.localStartWindow(state.copy(scheduledStartMonotonicSeconds = 123.125), 8.0, 8.125))
        assertEquals(null, SharedServerClient.localStartWindow(state.copy(playing = true), 8.0, 8.125))
        assertEquals(null, SharedServerClient.localStartWindow(state.copy(serverMonotonicSeconds = null), 8.0, 8.125))
    }
    @Test fun validatesMonotonicReservationPairWithoutChangingLegacyCountdown() {
        val state = org.json.JSONObject("""{"media_id":"m","position":1,"playing":false,"revision":3,"silent_pcm_probe":true,"scheduled_start_in":0.5,"server_monotonic_seconds":123.0,"scheduled_start_monotonic_seconds":123.5}""")
        val parsed = SharedServerClient.parseSession(state)
        assertEquals(123.0, parsed.serverMonotonicSeconds)
        assertEquals(123.5, parsed.scheduledStartMonotonicSeconds)
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state.put("scheduled_start_in", 0.1)) }
        state.put("scheduled_start_in", 0.5).remove("server_monotonic_seconds")
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state) }
        state.remove("scheduled_start_monotonic_seconds")
        assertEquals(0.5, SharedServerClient.parseSession(state).scheduledStartIn)
    }
    @Test fun parsesExplicitSilentProbeReservation() {
        val state = org.json.JSONObject("""{"media_id":"m","position":1,"playing":false,"revision":3}""")
        assertFalse(SharedServerClient.parseSession(state).silentPcmProbe)
        val reserved = SharedServerClient.parseSession(state.put("silent_pcm_probe", true).put("scheduled_start_in", 0.5))
        assertTrue(reserved.silentPcmProbe)
        assertEquals(0.5, reserved.scheduledStartIn)
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseSession(state.put("scheduled_start_in", -1))
        }
    }
    @Test fun pausedSeekMarkerCanPredateSnapshotButCannotBeFromTheFuture() {
        val state = org.json.JSONObject("""{"media_id":"m","position":1,"playing":false,"revision":3,"paused_seek_revision":3}""")
        assertEquals(3L, SharedServerClient.parseSession(state).pausedSeekRevision)
        assertEquals(3L, SharedServerClient.parseSession(state.put("revision", 4)).pausedSeekRevision)
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state.put("revision", 2)) }
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(state.put("revision", 3).put("playing", true)) }
    }
    @Test fun followerCanSeekWhileDeliberatelyPausedButNotWhileForcedToPause() {
        assertTrue(SharedFollowerPolicy.mayCorrect(true, false, false, true))
        assertTrue(SharedFollowerPolicy.mayCorrect(true, true, true, true))
        assertFalse(SharedFollowerPolicy.mayCorrect(true, true, false, true))
        assertFalse(SharedFollowerPolicy.mayCorrect(true, false, false, false))
        assertFalse(SharedFollowerPolicy.mayCorrect(false, false, false, true))
    }
    @Test fun seekRequiresTheOpenedMovieGenerationEvenWhenIdIsReused() {
        val state = SharedServerClient.Session("movie", 0.0, false, 10, false, true, null, mediaGeneration = 3)
        assertTrue(SharedServerClient.matchesOpenedMedia(state, "movie", 3))
        assertFalse(SharedServerClient.matchesOpenedMedia(state, "movie", 2))
        assertFalse(SharedServerClient.matchesOpenedMedia(state, "other", 3))
        assertFalse(SharedServerClient.matchesOpenedMedia(state, "movie", null))
        assertTrue(SharedServerClient.matchesOpenedMedia(state.copy(mediaGeneration = null), "movie", null))
    }
    @Test fun mediaGenerationIsOptionalButStrictWhenPresent() {
        val payload = org.json.JSONObject("""{"media_id":"m","position":0,"playing":false,"revision":1}""")
        assertEquals(null, SharedServerClient.parseSession(payload).mediaGeneration)
        assertEquals(7L, SharedServerClient.parseSession(payload.put("media_generation", 7)).mediaGeneration)
        for (bad in listOf(-1, 1.5, "7", true, org.json.JSONObject.NULL)) {
            assertThrows(IllegalArgumentException::class.java) {
                SharedServerClient.parseSession(payload.put("media_generation", bad))
            }
        }
    }

    @Test fun selectedHostAudioSourceIdentityIsStrictlyParsed() {
        val payload = org.json.JSONObject("""{"media_id":"m","position":0,"playing":false,
            "revision":1,"media_generation":7,"selected_audio_stream":4,
            "selected_audio_track_ordinal":1}""")
        val session = SharedServerClient.parseSession(payload)
        assertEquals(7L, session.mediaGeneration)
        assertEquals(4, session.selectedAudioStream)
        assertEquals(1, session.selectedAudioTrackOrdinal)

        for (invalid in listOf(-1, 1.5, "4", true, Int.MAX_VALUE.toLong() + 1)) {
            assertThrows(IllegalArgumentException::class.java) {
                SharedServerClient.parseSession(payload.put("selected_audio_stream", invalid))
            }
        }
        payload.put("selected_audio_stream", 4).put("selected_audio_track_ordinal", -1)
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseSession(payload)
        }
        payload.remove("selected_audio_stream")
        payload.put("selected_audio_track_ordinal", 1)
        assertThrows(IllegalArgumentException::class.java) {
            SharedServerClient.parseSession(payload)
        }
    }

    @Test fun liveRouteModeIsStrictAndLegacySilentRemainsCompatible() {
        fun session(mode: String?) = org.json.JSONObject("""{"media_id":"m","position":0,"playing":false,"revision":1,"preload_required":true,"preload_epoch":2,"quest_audio":{"epoch":3,"session":"s","phase":"landing"}}""").apply {
            if (mode != null) getJSONObject("quest_audio").put("mode", mode).put("leader", false).put("participant", true)
        }
        assertEquals("silent_capture_v1", SharedServerClient.parseSession(session(null)).questAudioMode)
        assertEquals("live_pcm_51_v1", SharedServerClient.parseSession(session("live_pcm_51_v1")).questAudioMode)
        assertTrue(SharedServerClient.parseSession(session("live_pcm_51_v1")).questAudioParticipant)
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(session("live_pcm_51_v1").apply { getJSONObject("quest_audio").put("leader", "true") }) }
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.parseSession(session("unknown")) }
    }
    @Test fun silentLeaseMustMatchPausedReadySnapshot() {
        val state = SharedServerClient.Session("media", 0.0, false, 7, false, true, null,
            preloadRequired = true, preloadEpoch = 3, preloadReady = true)
        val token = "ab".repeat(32)
        fun valid(s: SharedServerClient.Session = state, mode: String = "silent_capture_v1", epoch: Long = 1,
                  port: Long = 1234, key: String = token, media: String = "media", revision: Long = 7, preload: Long = 3) =
            SharedServerClient.validSilentLease(s, mode, epoch, port, key, media, revision, preload)
        assertTrue(valid())
        assertTrue(valid(mode = "live_pcm_51_v1"))
        assertFalse(valid(s = state.copy(playing = true)))
        assertFalse(valid(s = state.copy(audioEnabled = true)))
        assertFalse(valid(s = state.copy(preloadReady = false)))
        assertFalse(valid(mode = "audible"))
        assertFalse(valid(epoch = 0))
        assertFalse(valid(port = 65536))
        assertFalse(valid(key = "bad"))
        assertFalse(valid(media = "other"))
        assertFalse(valid(revision = 8))
        assertFalse(valid(preload = 4))
    }
    @Test fun externalAudioAndClockFlagsRejectMalformedValues() {
        assertFalse(SharedServerClient.sessionBoolean(false, null, false))
        assertTrue(SharedServerClient.sessionBoolean(false, null, true))
        assertTrue(SharedServerClient.sessionBoolean(true, true, false))
        assertFalse(SharedServerClient.sessionBoolean(true, false, true))
        for (bad in listOf(null, "true", "false", 0, 1)) {
            assertThrows(IllegalArgumentException::class.java) {
                SharedServerClient.sessionBoolean(true, bad, false)
            }
        }
    }
    @Test fun rejectsUnsafeOriginsBeforeConnecting() {
        for (origin in listOf("http://host", "https://user:pass@host", "https://host/path", "https://host/?x=1", "https://host:99999")) {
            assertThrows(IllegalArgumentException::class.java) {
                SharedServerClient.pair(origin, "01", "Quest")
            }
            assertThrows(IllegalArgumentException::class.java) { SharedServerClient.join(origin, "Quest") }
        }
    }

    @Test fun rejectsMissingPairingInputsBeforeConnecting() {
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.pair("https://host", "", "Quest") }
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.pair("https://host", "01", "") }
        assertThrows(IllegalArgumentException::class.java) { SharedServerClient.join("https://host", "") }
    }

    @Test fun pairingCodeIsExactlyTwoAsciiDigits() {
        for (code in listOf("00", "01", "99")) assertTrue(SharedServerClient.isValidPairingCode(code))
        for (code in listOf("", "1", "123456", " 01", "０１", "a1")) {
            assertFalse(SharedServerClient.isValidPairingCode(code))
            assertThrows(IllegalArgumentException::class.java) { SharedServerClient.pair("https://host", code, "Quest") }
        }
    }
}
