package com.tucavr.sync

import org.json.JSONObject
import com.tucavr.BuildConfig
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.math.BigInteger
import java.util.concurrent.CancellationException

private fun JSONObject.memberNames(): Set<String> = keys().asSequence().toSet()

internal fun hasQuestAudioTeardownCompletion(response: JSONObject): Boolean =
    response.opt("teardown_complete") == true

/** Cancellation boundary for one sampler generation's in-flight clock HTTP request. */
internal class ClockExchangeFence {
    private val lock = Any()
    private var cancelled = false
    private var activeConnection: HttpURLConnection? = null

    fun attach(connection: HttpURLConnection) {
        val cancelNow = synchronized(lock) {
            if (cancelled) {
                true
            } else {
                check(activeConnection == null) { "Clock request already active" }
                activeConnection = connection
                false
            }
        }
        if (cancelNow) {
            connection.disconnect()
            throw CancellationException("Clock sampling stopped")
        }
    }

    fun ensureActive() {
        if (synchronized(lock) { cancelled }) {
            throw CancellationException("Clock sampling stopped")
        }
    }

    fun detach(connection: HttpURLConnection) {
        val cancelledDuringRequest = synchronized(lock) {
            if (activeConnection === connection) activeConnection = null
            cancelled
        }
        if (cancelledDuringRequest) throw CancellationException("Clock sampling stopped")
    }

    fun cancel() {
        val connection = synchronized(lock) {
            cancelled = true
            activeConnection.also { activeConnection = null }
        }
        // Never hold the fence lock while platform disconnect wakes blocked I/O.
        if (connection != null) runCatching { connection.disconnect() }
    }
}

/** Synchronous API; callers must run it off the Android UI thread. Credentials are memory-only. */
internal class SharedServerClient private constructor(private val origin: String, private val token: String) {
    private val clientClockId = localClockId()
    private val clientClockOriginNs = System.nanoTime()
    private val clockExchangeLock = Any()
    data class Entry(val id: String, val name: String, val directory: Boolean)
    data class Identity(val mediaId: String, val name: String, val size: Long, val sha256: String)
    data class Barrier(val epoch: Long, val token: String, val target: Double)
    data class ClockExchange(val clientClockId: String, val clientSendNs: Long,
                             val serverClockId: String, val serverReceiveNs: Long,
                             val serverSendNs: Long, val clientReceiveNs: Long) {
        /** Arithmetic candidate only; half-nanosecond offset precision is retained. */
        fun estimate(): ClockEstimate = estimateClockExchange(this)
    }
    data class ClockEstimate(val clientClockId: String, val serverClockId: String,
                             val serverMinusClientOffsetTwiceNs: BigInteger,
                             val correctedRoundTripNs: BigInteger,
                             val uncertaintyTwiceNs: BigInteger,
                             val clientReceiveNs: Long, val serverSampleNs: Long)
    data class LocalDeadlineWindowNs(val earliestNs: Long, val latestNs: Long)
    /** Caller-owned limits for candidate start-window planning; no product defaults are implied. */
    internal data class LiveStartClockPolicy(
        val maxSampleAgeNs: Long,
        val maxUncertaintyTwiceNs: BigInteger,
        val maxOffsetDeviationTwiceNs: BigInteger,
        val maxTotalUncertaintyTwiceNs: BigInteger,
        val maxRelativeDriftPpb: Long,
        val minimumLocalLeadNs: Long,
        val maximumLocalWindowWidthNs: Long,
    ) {
        init {
            require(maxSampleAgeNs >= 0)
            require(maxUncertaintyTwiceNs.signum() >= 0)
            require(maxOffsetDeviationTwiceNs.signum() >= 0)
            require(maxTotalUncertaintyTwiceNs.signum() >= 0)
            require(maxRelativeDriftPpb >= 0)
            require(minimumLocalLeadNs > 0)
            require(maximumLocalWindowWidthNs >= 0)
        }
    }
    /** Absolute ticks in this client's System.nanoTime domain, not elapsedRealtime or server time. */
    internal data class ClientMonotonicDeadlineWindowNs(
        val clientClockId: String,
        val serverClockId: String,
        val serverDeadlineNs: Long,
        val earliestLocalNs: Long,
        val preferredLocalNs: Long,
        val latestLocalNs: Long,
    ) {
        init {
            require(Regex("[0-9a-f]{32}").matches(clientClockId))
            require(Regex("[0-9a-f]{32}").matches(serverClockId))
            require(serverDeadlineNs >= 0)
            require(earliestLocalNs <= preferredLocalNs && preferredLocalNs <= latestLocalNs)
        }
    }
    /** Bounded candidate history. Capacity and all selection limits are caller policy. */
    internal class ClockEstimateWindow(private val capacity: Int) {
        private val lock = Any()
        private val samplesByClient = linkedMapOf<String, java.util.ArrayDeque<ClockEstimate>>()

        init { require(capacity in 1..256) }

        fun retain(exchange: ClockExchange): ClockEstimate = retain(exchange.estimate())

        internal fun retain(estimate: ClockEstimate): ClockEstimate {
            synchronized(lock) {
                var samples = samplesByClient[estimate.clientClockId]
                if (samples == null || samples.lastOrNull()?.serverClockId != estimate.serverClockId) {
                    samples = java.util.ArrayDeque()
                    samplesByClient[estimate.clientClockId] = samples
                } else {
                    samples.remove(estimate)
                }
                samples.addLast(estimate)
                while (samples.size > capacity) samples.removeFirst()
            }
            return estimate
        }

        fun snapshot(): List<ClockEstimate> = synchronized(lock) {
            samplesByClient.values.flatMap { it.toList() }
        }

        fun clear() = synchronized(lock) { samplesByClient.clear() }

        internal fun replaceRoster(estimates: List<ClockEstimate>) = synchronized(lock) {
            samplesByClient.clear()
            estimates.forEach { estimate ->
                var samples = samplesByClient[estimate.clientClockId]
                if (samples == null || samples.lastOrNull()?.serverClockId != estimate.serverClockId) {
                    samples = java.util.ArrayDeque()
                    samplesByClient[estimate.clientClockId] = samples
                }
                samples.addLast(estimate)
                while (samples.size > capacity) samples.removeFirst()
            }
        }

        fun selectRoster(
            clientClockIds: Set<String>,
            serverClockId: String,
            nowServerNs: Long,
            maxAgeNs: Long,
            maxUncertaintyTwiceNs: BigInteger,
            maxOffsetDeviationTwiceNs: BigInteger,
        ): Map<String, ClockEstimate>? = selectRosterClockEstimatesServerTime(
            snapshot(), clientClockIds, serverClockId, nowServerNs, maxAgeNs,
            maxUncertaintyTwiceNs, maxOffsetDeviationTwiceNs)

        fun selectClient(
            clientClockId: String,
            serverClockId: String,
            nowServerNs: Long,
            maxAgeNs: Long,
            maxUncertaintyTwiceNs: BigInteger,
            maxOffsetDeviationTwiceNs: BigInteger,
        ): ClockEstimate? = selectClockEstimateServerTime(
            snapshot(), clientClockId, serverClockId, nowServerNs, maxAgeNs,
            maxUncertaintyTwiceNs, maxOffsetDeviationTwiceNs)
    }
    data class Session(val mediaId: String?, val position: Double, val playing: Boolean, val revision: Long,
                       val audioEnabled: Boolean, val referenceClockValid: Boolean, val mediaName: String?, val barrier: Barrier? = null,
                       val barrierError: String? = null, val preloadRequired: Boolean = false,
                       val preloadEpoch: Long = 0, val preloadReady: Boolean = false, val preloadError: String? = null,
                       val questAudio: QuestAudioId? = null, val questAudioPhase: String? = null,
                       val questAudioMode: String? = null, val questAudioLeader: Boolean = false,
                       val questAudioParticipant: Boolean = false, val mediaGeneration: Long? = null,
                       val pausedSeekRevision: Long? = null, val silentPcmProbe: Boolean = false,
                       val scheduledStartIn: Double? = null, val serverMonotonicSeconds: Double? = null,
                       val scheduledStartMonotonicSeconds: Double? = null, val silentStartPreparing: Boolean = false,
                       val liveStartTicket: LiveStartTicketInfo? = null,
                       val selectedAudioStream: Int? = null,
                       val selectedAudioTrackOrdinal: Int? = null,
                       val questAudioLifecycle: QuestAudioLifecycle? = null,
                       val audioDelayMs: Int = 0,
                       val audioDelayUpdatedAtMs: Long = 0L,
                       val autoCalibration: AutoCalibrationState? = null)

    data class AutoCalibrationResultEntry(
        val headset: String,
        val ok: Boolean,
        val delayMs: Int?,
        val deltaMs: Double?,
        val pulses: Int,
        val spreadMs: Double?,
        val error: String?,
    )

    data class AutoCalibrationState(
        val runId: String,
        val active: Boolean,
        val phase: String,
        val index: Int,
        val total: Int,
        val targetSelf: Boolean,
        val results: List<AutoCalibrationResultEntry>,
        val returnMediaId: String?,
        val returnPreload: Boolean? = null,
    )

    data class CalibrationState(val audioDelayMs: Int, val updatedAtMs: Long, val updated: Boolean = false)

    data class QuestAudioId(val epoch: Long, val session: String)
    data class LiveStartTicketInfo(val routeEpoch: Long, val routeSession: String,
                                   val generation: Long, val phase: String,
                                   val clockDomainId: String, val deadlineMonotonicNs: Long?,
                                   val armingDeadlineMonotonicNs: Long? = null,
                                   val outputCommitted: Boolean = false)
    data class QuestAudioLifecycle(val phase: String, val teardownPending: Boolean,
                                   val poisoned: Boolean)
    class QuestAudioLease(val id: QuestAudioId, val token: String, val port: Int, val source: String,
                          val mediaId: String, val revision: Long, val preloadEpoch: Long,
                          val mediaGeneration: Long, val selectedAudioStream: Int?,
                          val selectedAudioTrackOrdinal: Int?) {
        override fun toString() = "QuestAudioLease(redacted)"
    }

    /** Only called by the debug opt-in path. Never log the returned credential. */
    fun requestSilentQuestAudio(expected: Session, live: Boolean = false): QuestAudioLease {
        check(BuildConfig.DEBUG)
        require(!expected.playing && !expected.audioEnabled && expected.preloadRequired && expected.preloadReady && expected.mediaId != null)
        require(!live || (expected.mediaGeneration != null && expected.selectedAudioStream != null &&
            expected.selectedAudioTrackOrdinal != null))
        val json = request(origin, "/api/v1/quest-audio/request", token, JSONObject())
        val id = QuestAudioId(strictLong(json, "epoch"), checkedId(json.getString("session")))
        try {
            val credential = json.getString("token")
            val port = strictLong(json, "port")
            val source = checkedId(json.getString("source"))
            val media = checkedId(json.getString("media_id"))
            val revision = strictLong(json, "revision")
            val preload = strictLong(json, "preload_epoch")
            val mediaGeneration = strictLong(json, "media_generation").also { require(it >= 0) }
            val selectedAudioStream = if (json.isNull("selected_audio_stream")) null else
                strictLong(json, "selected_audio_stream").also { require(it in 0..Int.MAX_VALUE.toLong()) }.toInt()
            val selectedAudioTrackOrdinal = if (json.isNull("selected_audio_track_ordinal")) null else
                strictLong(json, "selected_audio_track_ordinal").also { require(it in 0..Int.MAX_VALUE.toLong()) }.toInt()
            val mode = json.getString("mode")
            require(mode == if (live) "live_pcm_51_v1" else "silent_capture_v1")
            require(validSilentLease(expected, mode, id.epoch, port, credential, media, revision, preload))
            require(expected.mediaGeneration == mediaGeneration &&
                expected.selectedAudioStream == selectedAudioStream &&
                expected.selectedAudioTrackOrdinal == selectedAudioTrackOrdinal)
            require(!live || selectedAudioStream != null && selectedAudioTrackOrdinal != null)
            require(source == id.session)
            return QuestAudioLease(id, credential, port.toInt(), source, media, revision, preload,
                mediaGeneration, selectedAudioStream, selectedAudioTrackOrdinal)
        } catch (e: Exception) {
            runCatching { cancelSilentQuestAudio(id) }
            throw e
        }
    }

    fun startSilentQuestAudio(id: QuestAudioId) {
        check(BuildConfig.DEBUG)
        request(origin, "/api/v1/quest-audio/start", token, questAudioBody(id))
    }
    fun bootstrapSilentQuestAudio(id: QuestAudioId) {
        check(BuildConfig.DEBUG)
        request(origin, "/api/v1/quest-audio/bootstrap", token, questAudioBody(id))
    }
    fun attachSilentQuestAudio(id: QuestAudioId, ticketGeneration: Long? = null) {
        check(BuildConfig.DEBUG)
        request(origin, "/api/v1/quest-audio/attached", token, questAudioBody(id, ticketGeneration))
    }
    fun cancelSilentQuestAudio(id: QuestAudioId) {
        check(BuildConfig.DEBUG)
        val response = request(origin, "/api/v1/quest-audio/cancel", token, questAudioBody(id))
        check(hasQuestAudioTeardownCompletion(response)) {
            "server did not confirm Quest audio teardown"
        }
    }
    fun mutedLiveQuestAudio(id: QuestAudioId, ticketGeneration: Long? = null) {
        check(BuildConfig.DEBUG)
        request(origin, "/api/v1/quest-audio/muted", token, questAudioBody(id, ticketGeneration))
    }
    fun armedLiveQuestAudio(id: QuestAudioId, ticketGeneration: Long? = null) {
        check(BuildConfig.DEBUG)
        request(origin, "/api/v1/quest-audio/armed", token, questAudioBody(id, ticketGeneration))
    }
    fun unavailableLiveQuestAudio(id: QuestAudioId) {
        check(BuildConfig.DEBUG)
        val response = request(origin, "/api/v1/quest-audio/unavailable", token, questAudioBody(id))
        check(hasQuestAudioTeardownCompletion(response)) {
            "server did not confirm Quest audio teardown"
        }
    }
    fun commitLiveQuestAudio(id: QuestAudioId, ticketGeneration: Long? = null) {
        check(BuildConfig.DEBUG)
        request(origin, "/api/v1/quest-audio/commit", token, questAudioBody(id, ticketGeneration))
    }
    fun reserveScheduledLiveStart(id: QuestAudioId): LiveStartTicketInfo {
        check(BuildConfig.DEBUG)
        val json = request(origin, "/api/v1/quest-audio/reserve-start", token,
            questAudioBody(id))
        return parseLiveStartTicket(json).also {
            require(it.routeEpoch == id.epoch && it.routeSession == id.session && it.phase == "preparing")
        }
    }
    /** Send only after installing the cancellable native plan for this exact route. */
    fun readyScheduledLiveStart(id: QuestAudioId, ticket: LiveStartTicketInfo,
                                window: ClientMonotonicDeadlineWindowNs) {
        check(BuildConfig.DEBUG)
        require(ticket.routeEpoch == id.epoch && ticket.routeSession == id.session)
        require(ticket.phase == "scheduled" && ticket.armingDeadlineMonotonicNs != null)
        require(window.clientClockId == clientClockId && window.serverClockId == ticket.clockDomainId)
        require(window.serverDeadlineNs == ticket.deadlineMonotonicNs)
        val body = questAudioBody(id, ticket.generation)
            .put("client_clock_id", clientClockId)
            .put("arming_deadline_monotonic_ns", ticket.armingDeadlineMonotonicNs)
            .put("deadline_monotonic_ns", ticket.deadlineMonotonicNs)
        request(origin, "/api/v1/quest-audio/start-ready", token, body)
    }

    /** Plan this exact scheduled ticket from this client's retained clock roster. */
    internal fun planScheduledLiveStart(
        ticket: LiveStartTicketInfo,
        estimates: ClockEstimateWindow,
        policy: LiveStartClockPolicy,
    ): ClientMonotonicDeadlineWindowNs? {
        if (ticket.phase != "scheduled" || ticket.deadlineMonotonicNs == null) return null
        val clientNowNs = System.nanoTime()
        val clientNowRelativeNs = BigInteger.valueOf(clientNowNs)
            .subtract(BigInteger.valueOf(clientClockOriginNs))
        if (clientNowRelativeNs.signum() < 0 || clientNowRelativeNs.bitLength() > 63) return null
        val latest = estimates.snapshot()
            .asSequence()
            .filter { it.clientClockId == clientClockId && it.serverClockId == ticket.clockDomainId }
            .maxByOrNull { it.clientReceiveNs } ?: return null
        val latestReceiveNs = BigInteger.valueOf(latest.clientReceiveNs)
        if (clientNowRelativeNs < latestReceiveNs || latest.serverSampleNs < 0) return null
        // The response can still be in flight when the client samples its clock.
        // Add one full corrected RTT to produce an upper bound for server "now".
        val elapsed = clientNowRelativeNs.subtract(latestReceiveNs)
        val serverNowUpper = BigInteger.valueOf(latest.serverSampleNs)
            .add(elapsed)
            .add(latest.correctedRoundTripNs.max(BigInteger.ZERO))
        if (serverNowUpper.signum() < 0 || serverNowUpper.bitLength() > 63) return null
        return planLiveStartWindow(
            estimates, clientClockId, ticket.clockDomainId, clientClockOriginNs,
            clientNowNs, serverNowUpper.toLong(), ticket.deadlineMonotonicNs, policy,
        )
    }
    fun questAudioAddress(lease: QuestAudioLease): String {
        val name = URI(origin).host
        require(name != null && name.isNotEmpty())
        val host = java.net.InetAddress.getByName(name).hostAddress ?: error("No server address")
        return if (host.contains(':') && !host.startsWith("[")) "[$host]:${lease.port}" else "$host:${lease.port}"
    }
    private fun questAudioBody(id: QuestAudioId, ticketGeneration: Long? = null): JSONObject {
        require(id.epoch > 0)
        require(ticketGeneration == null || ticketGeneration > 0)
        return JSONObject().put("epoch", id.epoch).put("session", checkedId(id.session)).also {
            if (ticketGeneration != null) it.put("ticket_generation", ticketGeneration)
        }
    }

    class HttpError(val status: Int, val safeReason: String? = null) : Exception("Shared server HTTP $status")
    internal data class ClockExchangeResponse(val json: JSONObject,
                                              val clientSendNs: Long,
                                              val clientReceiveNs: Long)

    fun library(directoryId: String? = null): List<Entry> {
        val suffix = directoryId?.let { "/${checkedId(it)}" } ?: ""
        val entries = request(origin, "/api/v1/library$suffix", token, null).getJSONArray("entries")
        return (0 until entries.length()).map { index ->
            val entry = entries.getJSONObject(index)
            val type = entry.getString("type")
            require(type == "file" || type == "directory")
            Entry(checkedId(entry.getString("id")), entry.getString("name"), type == "directory")
        }
    }

    fun session(): Session = parseSession(request(origin, "/api/v1/session", token, null))

    /** One clock sample only; callers select/filter repeated samples themselves. */
    fun exchangeClock(): ClockExchange = synchronized(clockExchangeLock) {
        val exchange = requestClockExchange(origin, token, clientClockId, clientClockOriginNs)
        parseClockExchange(exchange.json, clientClockId,
            exchange.clientSendNs, exchange.clientReceiveNs)
    }

    /** Clock-sampler request; the fence disconnects transport I/O on lifecycle stop. */
    internal fun exchangeClock(fence: ClockExchangeFence,
                               open: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection }): ClockExchange =
        synchronized(clockExchangeLock) {
            fence.ensureActive()
            val exchange = requestClockExchange(origin, token, clientClockId,
                clientClockOriginNs, open = open, clockFence = fence)
            fence.ensureActive()
            parseClockExchange(exchange.json, clientClockId,
                exchange.clientSendNs, exchange.clientReceiveNs)
        }

    /** Exchange and receipt one sample; roster refresh is an explicit caller cadence. */
    fun exchangeClock(window: ClockEstimateWindow): ClockEstimate {
        val exchange = exchangeClockWithReceipt()
        window.retain(exchange)
        return exchange.estimate()
    }

    /** Complete a paired exchange and receipt without mutating a caller-owned window. */
    internal fun exchangeClockWithReceipt(): ClockExchange = synchronized(clockExchangeLock) {
        val exchange = exchangeClock()
        check(submitClockReceipt(exchange)) { "Clock receipt was superseded" }
        exchange
    }

    /** Synchronous convenience path when one caller owns the whole cycle. */
    internal fun exchangeClockWithReceipt(
        fence: ClockExchangeFence,
        open: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection },
    ): ClockExchange =
        synchronized(clockExchangeLock) {
            val exchange = exchangeClock(fence, open)
            fence.ensureActive()
            check(submitClockReceipt(exchange, fence, open)) { "Clock receipt was superseded" }
            exchange
        }

    /** Submit this token's latest completed t1..t4 sample to the server-side roster cache. */
    fun submitClockReceipt(exchange: ClockExchange): Boolean {
        return submitClockReceipt(exchange, null)
    }

    internal fun submitClockReceipt(
        exchange: ClockExchange,
        fence: ClockExchangeFence?,
        open: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection },
    ): Boolean {
        require(exchange.clientClockId == clientClockId)
        fence?.ensureActive()
        val receipt = JSONObject()
            .put("client_clock_id", exchange.clientClockId)
            .put("client_send_ns", exchange.clientSendNs)
            .put("server_clock_id", exchange.serverClockId)
            .put("server_receive_ns", exchange.serverReceiveNs)
            .put("server_send_ns", exchange.serverSendNs)
            .put("client_receive_ns", exchange.clientReceiveNs)
        val result = request(origin, "/api/v1/clock/receipt", token, receipt,
            open = open, clockFence = fence)
        require(result.memberNames() == setOf("accepted"))
        return result.get("accepted") as? Boolean ?: throw IllegalArgumentException("Invalid clock receipt")
    }

    /** Import raw samples only when the server confirms the exact two-player roster. */
    fun refreshClockRoster(window: ClockEstimateWindow): Boolean {
        val samples = fetchClockRoster()
        if (samples == null) {
            window.clear()
            return false
        }
        window.replaceRoster(samples)
        return true
    }

    /** Fetch without mutating a window so lifecycle owners can fence late responses. */
    internal fun fetchClockRoster(
        fence: ClockExchangeFence? = null,
        open: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection },
    ): List<ClockEstimate>? {
        fence?.ensureActive()
        val json = try {
            request(origin, "/api/v1/clock/roster", token, null, open = open, clockFence = fence)
        } catch (e: HttpError) {
            if (e.status == 409) return null
            throw e
        }
        return parseClockRoster(json, clientClockId)
    }

    fun identity(id: String): Identity {
        val checked = checkedId(id)
        val json = request(origin, "/api/v1/media/$checked/identity", token, null, 600000)
        val sizeValue = json.get("size")
        require(sizeValue is Int || sizeValue is Long)
        val size = (sizeValue as Number).toLong()
        val digest = json.getString("sha256")
        require(json.getString("media_id") == checked && size >= 0 && Regex("[0-9a-f]{64}").matches(digest))
        return Identity(checked, json.getString("name").take(512), size, digest)
    }

    fun readiness(barrier: Barrier? = null, landed: Double? = null) {
        val body = JSONObject().put("capability", "seek_landing_v1")
        if (barrier != null && landed != null) {
            require(landed.isFinite() && landed >= barrier.target && landed <= barrier.target + 2.0)
            body.put("token", barrier.token).put("epoch", barrier.epoch)
                .put("target_seconds", barrier.target).put("landed_pts_seconds", landed)
        } else require(barrier == null && landed == null)
        request(origin, "/api/v1/readiness", token, body)
    }

    internal fun acknowledgeSilentStart(state: Session) {
        require(state.silentPcmProbe && !state.playing && (state.scheduledStartIn ?: 0.0) > 0)
        request(origin, "/api/v1/readiness", token, JSONObject().put("capability", "silent_start_v1")
            .put("revision", state.revision).put("muted", true))
    }

    fun preload(mediaId: String, epoch: Long, identity: Identity? = null) {
        require(epoch > 0)
        val body = JSONObject().put("mode", if (identity == null) "pending" else "ready")
            .put("media_id", checkedId(mediaId)).put("epoch", epoch)
        if (identity != null) {
            require(identity.mediaId == mediaId && identity.size >= 0 && Regex("[0-9a-f]{64}").matches(identity.sha256))
            body.put("sha256", identity.sha256).put("size", identity.size)
        }
        request(origin, "/api/v1/preload", token, body)
    }

    internal fun serverOrigin(): String = origin

    fun leave() {
        request(origin, "/api/v1/participant/leave", token, JSONObject())
    }

    fun getCalibration(): CalibrationState {
        val json = request(origin, "/api/v1/calibration", token, null)
        return CalibrationState(
            audioDelayMs = json.optInt("audio_delay_ms", 0).coerceIn(-500, 500),
            updatedAtMs = json.optLong("updated_at_ms", 0L).coerceAtLeast(0L),
        )
    }

    fun setCalibration(audioDelayMs: Int, updatedAtMs: Long): CalibrationState {
        val clamped = audioDelayMs.coerceIn(-500, 500)
        val ts = updatedAtMs.coerceAtLeast(0L)
        val body = JSONObject()
            .put("audio_delay_ms", clamped)
            .put("updated_at_ms", ts)
        val json = request(origin, "/api/v1/calibration", token, body)
        return CalibrationState(
            audioDelayMs = json.optInt("audio_delay_ms", clamped).coerceIn(-500, 500),
            updatedAtMs = json.optLong("updated_at_ms", ts).coerceAtLeast(0L),
            updated = json.optBoolean("updated", false),
        )
    }

    /** Include expectedRevision to prevent overwriting a newer command; HTTP 409 is surfaced. */
    fun update(mediaId: String? = null, position: Double? = null, playing: Boolean? = null, expectedRevision: Long? = null, readinessRequired: Boolean? = null, preloadRequired: Boolean? = null, commandId: String? = null, expectedMediaGeneration: Long? = null): Session {
        val body = JSONObject()
        if (mediaId != null) body.put("media_id", checkedId(mediaId))
        if (position != null) { require(position.isFinite() && position >= 0); body.put("position", position) }
        if (playing != null) body.put("playing", playing)
        if (expectedRevision != null) { require(expectedRevision >= 0); body.put("expected_revision", expectedRevision) }
        if (commandId != null) body.put("command_id", commandId)
        if (expectedMediaGeneration != null) body.put("expected_media_generation", expectedMediaGeneration)
        if (readinessRequired != null) body.put("readiness_required", readinessRequired)
        if (preloadRequired != null) body.put("preload_required", preloadRequired)
        require(body.length() > 0)
        return parseSession(request(origin, "/api/v1/session", token, body))
    }

    /** Selection and mode are one revision-checked command, never a later policy update. */
    fun selectMedia(mediaId: String, preloaded: Boolean, current: Session): Session =
        update(
            mediaId = mediaId,
            position = 0.0,
            playing = !preloaded,
            expectedRevision = current.revision,
            readinessRequired = SharedReadinessPolicy.requiredForPlay(current.audioEnabled, !preloaded),
            preloadRequired = preloaded,
            commandId = if (current.mediaGeneration != null) java.util.UUID.randomUUID().toString() else null,
        )

    internal fun seekOpenedMedia(current: Session, openedId: String, openedGeneration: Long?,
                                 position: Double, commandId: String, preloaded: Boolean): Session {
        require(matchesOpenedMedia(current, openedId, openedGeneration)) { "Shared movie changed" }
        return update(position = position, expectedRevision = current.revision,
            commandId = commandId.takeIf { openedGeneration != null }, expectedMediaGeneration = openedGeneration,
            readinessRequired = if (preloaded && current.playing) true else
                SharedReadinessPolicy.requiredForPlay(current.audioEnabled, current.playing))
    }

    fun startAutoCalibration(returnMediaId: String? = null, returnPreload: Boolean? = null): AutoCalibrationState {
        val body = JSONObject()
        if (returnMediaId != null) body.put("return_media_id", checkedId(returnMediaId))
        if (returnPreload != null) body.put("return_preload", returnPreload)
        return parseAutoCalibration(request(origin, "/api/v1/auto-calibrate/start", token, body))!!
    }

    fun reportAutoCalibration(
        runId: String,
        ok: Boolean,
        delayMs: Int?,
        deltaMs: Double?,
        pulses: Int,
        spreadMs: Double?,
        error: String?,
    ): AutoCalibrationState {
        val body = JSONObject()
            .put("run_id", runId)
            .put("ok", ok)
            .put("pulses", pulses)
        if (delayMs != null) body.put("delay_ms", delayMs)
        if (deltaMs != null && deltaMs.isFinite()) body.put("delta_ms", deltaMs)
        if (spreadMs != null && spreadMs.isFinite()) body.put("spread_ms", spreadMs)
        if (error != null) body.put("error", error.take(160))
        return parseAutoCalibration(request(origin, "/api/v1/auto-calibrate/report", token, body))!!
    }

    fun cancelAutoCalibration(): AutoCalibrationState? =
        parseAutoCalibration(request(origin, "/api/v1/auto-calibrate/cancel", token, JSONObject()))

    fun mediaUrl(id: String): String = "$origin/api/v1/media/${checkedId(id)}"

    /** Select a soundtrack ordinal for all enrolled headsets on the active shared movie. */
    fun selectAudioTrack(mediaId: String, mediaGeneration: Long, expectedRevision: Long, trackOrdinal: Int): Session {
        require(mediaGeneration >= 0 && expectedRevision >= 0 && trackOrdinal >= 0)
        val body = JSONObject()
            .put("media_id", checkedId(mediaId))
            .put("media_generation", mediaGeneration)
            .put("expected_revision", expectedRevision)
            .put("track_ordinal", trackOrdinal)
        return parseSession(request(origin, "/api/v1/participant/audio-track", token, body))
    }

    // This must only be passed to a range source scoped to mediaUrl's exact origin.
    fun authorizationHeader(): String = "Bearer $token"

    companion object {
        private val idPattern = Regex("[A-Za-z0-9_-]{1,256}")
        private val clockIdPattern = Regex("[0-9a-f]{32}")
        internal fun matchesOpenedMedia(current: Session, id: String, generation: Long?): Boolean =
            current.mediaId == id && current.mediaGeneration == generation

        private fun checkedId(id: String): String { require(idPattern.matches(id)); return id }

        internal fun requestClockExchange(
            origin: String,
            token: String,
            clientClockId: String,
            clockOriginNs: Long,
            nowNs: () -> Long = System::nanoTime,
            open: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection },
            clockFence: ClockExchangeFence? = null,
        ): ClockExchangeResponse {
            require(clockIdPattern.matches(clientClockId))
            val conn = open(origin + "/api/v1/clock/exchange")
            clockFence?.attach(conn)
            try {
                clockFence?.ensureActive()
                conn.connectTimeout = 1000
                conn.readTimeout = 1000
                conn.instanceFollowRedirects = false
                conn.useCaches = false
                conn.setRequestProperty("Accept", "application/json")
                conn.setRequestProperty("Authorization", "Bearer $token")
                conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                conn.requestMethod = "POST"
                conn.doOutput = true

                // Acquire/configure the stream before t1; capture immediately before
                // the first body byte. t4 follows the full response-body read.
                val prefix = "{\"client_clock_id\":\"$clientClockId\",\"client_send_ns\":"
                    .toByteArray(Charsets.UTF_8)
                val suffix = "}".toByteArray(Charsets.UTF_8)
                // Long timestamps use at most 19 decimal digits. JSON whitespace
                // before the integer keeps body length fixed for one timed write.
                val timestampOffset = prefix.size
                val body = ByteArray(prefix.size + 19 + suffix.size) { ' '.code.toByte() }
                prefix.copyInto(body)
                suffix.copyInto(body, prefix.size + 19)
                conn.setFixedLengthStreamingMode(body.size)
                val clientSendNs = conn.outputStream.use { output ->
                    val sendNs = nowNs() - clockOriginNs
                    require(sendNs >= 0)
                    var remaining = sendNs
                    var index = timestampOffset + 18
                    do {
                        body[index--] = ('0'.code + (remaining % 10).toInt()).toByte()
                        remaining /= 10
                    } while (remaining > 0)
                    output.write(body)
                    sendNs
                }
                val status = conn.responseCode
                clockFence?.ensureActive()
                if (status != 200) throw HttpError(status)
                val text = conn.inputStream.bufferedReader(Charsets.UTF_8).use { reader ->
                    val out = StringBuilder()
                    val buffer = CharArray(4096)
                    while (true) {
                        val n = reader.read(buffer)
                        if (n < 0) break
                        out.append(buffer, 0, n)
                        require(out.length <= 65536)
                    }
                    out.toString()
                }
                clockFence?.ensureActive()
                val clientReceiveNs = nowNs() - clockOriginNs
                require(clientReceiveNs >= clientSendNs)
                return ClockExchangeResponse(JSONObject(text), clientSendNs, clientReceiveNs)
            } finally {
                if (clockFence == null) {
                    conn.disconnect()
                } else {
                    try {
                        clockFence.detach(conn)
                    } finally {
                        conn.disconnect()
                    }
                }
            }
        }

        private fun strictLong(json: JSONObject, key: String): Long {
            val value = json.get(key)
            require(value is Int || value is Long)
            return (value as Number).toLong()
        }

        private fun clockTimestampLong(json: JSONObject, key: String): Long {
            val value = json.get(key)
            require(value is Int || value is Long) { "Invalid monotonic timestamp" }
            return (value as Number).toLong()
        }
        internal fun parseClockExchange(json: JSONObject, expectedClientClockId: String,
                                        expectedClientSendNs: Long,
                                        clientReceiveNs: Long): ClockExchange {
            require(clockIdPattern.matches(expectedClientClockId))
            require(expectedClientSendNs >= 0 && clientReceiveNs >= expectedClientSendNs)
            require(json.memberNames() == setOf("client_clock_id", "client_send_ns", "server_clock_id",
                "server_receive_ns", "server_send_ns"))
            val clientClockId = json.getString("client_clock_id")
            val clientSendNs = clockTimestampLong(json, "client_send_ns")
            val serverClockId = json.getString("server_clock_id")
            val serverReceiveNs = clockTimestampLong(json, "server_receive_ns")
            val serverSendNs = clockTimestampLong(json, "server_send_ns")
            require(clientClockId == expectedClientClockId && clientSendNs == expectedClientSendNs)
            require(clockIdPattern.matches(serverClockId))
            require(serverReceiveNs >= 0 && serverSendNs >= serverReceiveNs)
            return ClockExchange(clientClockId, clientSendNs, serverClockId,
                serverReceiveNs, serverSendNs, clientReceiveNs)
        }

        internal fun parseClockRoster(json: JSONObject,
                                       requiredClientClockId: String? = null): List<ClockEstimate> {
            require(json.memberNames() == setOf("server_clock_id", "participants"))
            val serverClockId = json.get("server_clock_id") as? String
                ?: throw IllegalArgumentException("Invalid roster clock domain")
            require(clockIdPattern.matches(serverClockId))
            if (requiredClientClockId != null) require(clockIdPattern.matches(requiredClientClockId))
            val participants = json.get("participants") as? org.json.JSONArray
                ?: throw IllegalArgumentException("Invalid clock roster")
            require(participants.length() >= 1)
            val seenClientIds = mutableSetOf<String>()
            val estimates = mutableListOf<ClockEstimate>()
            for (index in 0 until participants.length()) {
                val participant = participants.getJSONObject(index)
                require(participant.memberNames() == setOf("client_clock_id", "samples"))
                val clientClockId = participant.get("client_clock_id") as? String
                    ?: throw IllegalArgumentException("Invalid roster client clock")
                require(clockIdPattern.matches(clientClockId) && seenClientIds.add(clientClockId))
                val samples = participant.get("samples") as? org.json.JSONArray
                    ?: throw IllegalArgumentException("Invalid roster samples")
                require(samples.length() <= 8)
                for (sampleIndex in 0 until samples.length()) {
                    val sample = samples.getJSONObject(sampleIndex)
                    require(sample.memberNames() == setOf("client_send_ns", "server_receive_ns",
                        "server_send_ns", "client_receive_ns"))
                    val exchange = ClockExchange(
                        clientClockId,
                        clockTimestampLong(sample, "client_send_ns"),
                        serverClockId,
                        clockTimestampLong(sample, "server_receive_ns"),
                        clockTimestampLong(sample, "server_send_ns"),
                        clockTimestampLong(sample, "client_receive_ns"))
                    estimates.add(exchange.estimate())
                }
            }
            require(seenClientIds.size == participants.length())
            require(requiredClientClockId == null || requiredClientClockId in seenClientIds) {
                "Clock roster does not include this client"
            }
            return estimates
        }

        internal fun estimateClockExchange(sample: ClockExchange): ClockEstimate {
            require(clockIdPattern.matches(sample.clientClockId))
            require(clockIdPattern.matches(sample.serverClockId))
            require(sample.clientSendNs >= 0 && sample.serverReceiveNs >= 0 &&
                sample.serverSendNs >= sample.serverReceiveNs &&
                sample.clientReceiveNs >= sample.clientSendNs)
            val t1 = BigInteger.valueOf(sample.clientSendNs)
            val t2 = BigInteger.valueOf(sample.serverReceiveNs)
            val t3 = BigInteger.valueOf(sample.serverSendNs)
            val t4 = BigInteger.valueOf(sample.clientReceiveNs)
            val correctedRoundTrip = t4.subtract(t1).subtract(t3.subtract(t2))
            val offsetTwice = t2.subtract(t1).add(t3.subtract(t4))
            return ClockEstimate(sample.clientClockId, sample.serverClockId,
                offsetTwice, correctedRoundTrip, correctedRoundTrip.abs(),
                sample.clientReceiveNs, sample.serverSendNs)
        }

        internal fun selectRosterClockEstimatesServerTime(
            estimates: List<ClockEstimate>,
            clientClockIds: Set<String>,
            serverClockId: String,
            nowServerNs: Long,
            maxAgeNs: Long,
            maxUncertaintyTwiceNs: BigInteger,
            maxOffsetDeviationTwiceNs: BigInteger,
        ): Map<String, ClockEstimate>? {
            require(clientClockIds.isNotEmpty() && clientClockIds.all { clockIdPattern.matches(it) })
            require(clockIdPattern.matches(serverClockId))
            require(nowServerNs >= 0 && maxAgeNs >= 0)
            require(maxUncertaintyTwiceNs.signum() >= 0 && maxOffsetDeviationTwiceNs.signum() >= 0)
            val selected = linkedMapOf<String, ClockEstimate>()
            for (clientClockId in clientClockIds.sorted()) {
                selected[clientClockId] = selectClockEstimateServerTime(
                    estimates, clientClockId, serverClockId, nowServerNs, maxAgeNs,
                    maxUncertaintyTwiceNs, maxOffsetDeviationTwiceNs) ?: return null
            }
            return selected
        }

        internal fun selectClockEstimateServerTime(
            estimates: List<ClockEstimate>,
            clientClockId: String,
            serverClockId: String,
            nowServerNs: Long,
            maxAgeNs: Long,
            maxUncertaintyTwiceNs: BigInteger,
            maxOffsetDeviationTwiceNs: BigInteger,
        ): ClockEstimate? {
            require(clockIdPattern.matches(clientClockId) && clockIdPattern.matches(serverClockId))
            require(nowServerNs >= 0 && maxAgeNs >= 0)
            require(maxUncertaintyTwiceNs.signum() >= 0 && maxOffsetDeviationTwiceNs.signum() >= 0)
            if (estimates.any { estimate ->
                    !clockIdPattern.matches(estimate.clientClockId) ||
                        !clockIdPattern.matches(estimate.serverClockId) ||
                        estimate.uncertaintyTwiceNs != estimate.correctedRoundTripNs.abs() ||
                        estimate.clientReceiveNs < 0 || estimate.serverSampleNs < 0
                }) return null
            val fresh = estimates.filter { estimate ->
                estimate.clientClockId == clientClockId && estimate.serverClockId == serverClockId &&
                    estimate.serverSampleNs <= nowServerNs &&
                    nowServerNs - estimate.serverSampleNs <= maxAgeNs &&
                    estimate.uncertaintyTwiceNs <= maxUncertaintyTwiceNs
            }
            if (fresh.isEmpty()) return null
            val offsets = fresh.map { it.serverMinusClientOffsetTwiceNs }.sorted()
            val middle = offsets.size / 2
            val medianOffsetTwice = if (offsets.size % 2 == 1) {
                offsets[middle].multiply(BigInteger.valueOf(2))
            } else {
                offsets[middle - 1].add(offsets[middle])
            }
            val deviationLimit = maxOffsetDeviationTwiceNs.multiply(BigInteger.valueOf(2))
            val consistent = fresh.filter { estimate ->
                estimate.serverMinusClientOffsetTwiceNs.multiply(BigInteger.valueOf(2))
                    .subtract(medianOffsetTwice).abs() <= deviationLimit
            }
            return consistent.minWithOrNull(
                compareBy<ClockEstimate> { it.uncertaintyTwiceNs }
                    .thenByDescending { it.serverSampleNs })
        }

        /** Candidate-only conversion. Drift is a caller-supplied relative-frequency bound in ppb. */
        internal fun candidateLocalDeadlineWindow(
            estimate: ClockEstimate,
            clientClockId: String,
            serverClockId: String,
            serverDeadlineNs: Long,
            nowServerNs: Long,
            maxSampleAgeNs: Long,
            maxTotalUncertaintyTwiceNs: BigInteger,
            maxRelativeDriftPpb: Long,
        ): LocalDeadlineWindowNs? {
            require(clockIdPattern.matches(clientClockId) && clockIdPattern.matches(serverClockId))
            require(serverDeadlineNs >= 0 && nowServerNs >= 0 && maxSampleAgeNs >= 0 &&
                maxRelativeDriftPpb >= 0)
            require(maxTotalUncertaintyTwiceNs.signum() >= 0)
            if (serverDeadlineNs <= nowServerNs ||
                estimate.clientClockId != clientClockId || estimate.serverClockId != serverClockId ||
                estimate.clientReceiveNs < 0 || estimate.serverSampleNs < 0 ||
                estimate.uncertaintyTwiceNs != estimate.correctedRoundTripNs.abs() ||
                estimate.uncertaintyTwiceNs.signum() < 0 ||
                estimate.serverSampleNs > nowServerNs || nowServerNs - estimate.serverSampleNs > maxSampleAgeNs) {
                return null
            }
            val horizonNs = BigInteger.valueOf(serverDeadlineNs)
                .subtract(BigInteger.valueOf(estimate.serverSampleNs))
            val driftMarginNs = horizonNs.multiply(BigInteger.valueOf(maxRelativeDriftPpb))
                .add(BigInteger.valueOf(999_999_999L))
                .divide(BigInteger.valueOf(1_000_000_000L))
            val twiceUncertainty = estimate.uncertaintyTwiceNs
                .add(driftMarginNs.multiply(BigInteger.valueOf(2)))
            if (twiceUncertainty > maxTotalUncertaintyTwiceNs) return null
            val twiceCenter = BigInteger.valueOf(serverDeadlineNs).multiply(BigInteger.valueOf(2))
                .subtract(estimate.serverMinusClientOffsetTwiceNs)
            val twiceEarliest = twiceCenter.subtract(twiceUncertainty)
            val twiceLatest = twiceCenter.add(twiceUncertainty)
            if (twiceEarliest.signum() < 0 || twiceLatest.signum() < 0) return null
            val earliest = twiceEarliest.add(BigInteger.ONE).divide(BigInteger.valueOf(2))
            val latest = twiceLatest.divide(BigInteger.valueOf(2))
            if (earliest > latest || earliest.bitLength() > 63 || latest.bitLength() > 63) return null
            return LocalDeadlineWindowNs(earliest.toLong(), latest.toLong())
        }

        /**
         * Candidate-only composition of the selected clock estimate and deadline converter.
         * Selection is checked at the planned server deadline so the sample remains fresh at
         * release; the converted window is then translated from this client's elapsed origin
         * into its signed System.nanoTime domain. This does not schedule playback or measure output.
         */
        internal fun planLiveStartWindow(
            estimates: ClockEstimateWindow,
            clientClockId: String,
            serverClockId: String,
            clientClockOriginNs: Long,
            clientNowMonotonicNs: Long,
            nowServerNs: Long,
            serverDeadlineNs: Long,
            policy: LiveStartClockPolicy,
        ): ClientMonotonicDeadlineWindowNs? {
            require(clockIdPattern.matches(clientClockId) && clockIdPattern.matches(serverClockId))
            require(nowServerNs >= 0 && serverDeadlineNs >= 0)
            if (serverDeadlineNs <= nowServerNs) return null

            // Samples must be valid at the future release time, not merely when planning begins.
            val estimate = estimates.selectClient(
                clientClockId, serverClockId, serverDeadlineNs, policy.maxSampleAgeNs,
                policy.maxUncertaintyTwiceNs, policy.maxOffsetDeviationTwiceNs,
            ) ?: return null
            val relativeWindow = candidateLocalDeadlineWindow(
                estimate, clientClockId, serverClockId, serverDeadlineNs, nowServerNs,
                policy.maxSampleAgeNs, policy.maxTotalUncertaintyTwiceNs,
                policy.maxRelativeDriftPpb,
            ) ?: return null

            val origin = BigInteger.valueOf(clientClockOriginNs)
            val now = BigInteger.valueOf(clientNowMonotonicNs)
            val nowRelative = now.subtract(origin)
            if (nowRelative.signum() < 0 || nowRelative.bitLength() > 63) return null

            val earliest = origin.add(BigInteger.valueOf(relativeWindow.earliestNs))
            val latest = origin.add(BigInteger.valueOf(relativeWindow.latestNs))
            val longMin = BigInteger.valueOf(Long.MIN_VALUE)
            val longMax = BigInteger.valueOf(Long.MAX_VALUE)
            if (earliest < longMin || latest > longMax) return null
            val width = latest.subtract(earliest)
            if (width > BigInteger.valueOf(policy.maximumLocalWindowWidthNs)) return null
            if (earliest.subtract(now) < BigInteger.valueOf(policy.minimumLocalLeadNs)) return null

            val preferred = earliest.add(width.divide(BigInteger.valueOf(2)))
            return ClientMonotonicDeadlineWindowNs(
                clientClockId, serverClockId, serverDeadlineNs,
                earliest.toLong(), preferred.toLong(), latest.toLong(),
            )
        }

        private fun localClockId(): String = java.util.UUID.randomUUID().toString()
            .replace("-", "")
        internal fun validSilentLease(expected: Session, mode: String, epoch: Long, port: Long,
                                      credential: String, media: String, revision: Long, preload: Long): Boolean =
            !expected.playing && !expected.audioEnabled && expected.preloadRequired && expected.preloadReady &&
                expected.mediaId != null && mode in setOf("silent_capture_v1", "live_pcm_51_v1") && epoch > 0 && port in 1..65535 &&
                Regex("[0-9a-f]{64}").matches(credential) && media == expected.mediaId &&
                revision == expected.revision && preload > 0 && preload == expected.preloadEpoch
        fun isValidPairingCode(code: String): Boolean = code.length == 2 && code.all { it in '0'..'9' }

        fun pair(rawOrigin: String, code: String, clientName: String, allowInsecureHttp: Boolean = false): SharedServerClient {
            require(isValidPairingCode(code))
            return authenticate(rawOrigin, clientName, allowInsecureHttp, "/api/v1/pair", code)
        }

        fun join(rawOrigin: String, clientName: String, allowInsecureHttp: Boolean = false): SharedServerClient =
            authenticate(rawOrigin, clientName, allowInsecureHttp, "/api/v1/join", null)

        private fun authenticate(rawOrigin: String, clientName: String, allowInsecureHttp: Boolean, path: String, code: String?): SharedServerClient {
            val uri = URI(rawOrigin.trim())
            require((uri.scheme == "https" || (allowInsecureHttp && uri.scheme == "http")) &&
                !uri.host.isNullOrBlank() && uri.userInfo == null && uri.query == null && uri.fragment == null &&
                (uri.path.isNullOrEmpty() || uri.path == "/") && (uri.port == -1 || uri.port in 1..65535))
            require(clientName.isNotBlank())
            val origin = "${uri.scheme}://${uri.rawAuthority}"
            val body = JSONObject().put("client_name", clientName)
            if (code != null) body.put("code", code)
            val token = request(origin, path, null, body).getString("token")
            require(token.isNotBlank() && token.none { it <= ' ' || it == '\u007f' })
            return SharedServerClient(origin, token)
        }

        internal fun parseSession(json: JSONObject): Session {
            val mediaId = if (json.isNull("media_id")) null else checkedId(json.getString("media_id"))
            val position = (json.get("position") as Number).toDouble()
            val playing = json.get("playing") as Boolean
            val revision = (json.get("revision") as Number).toLong()
            require(position.isFinite() && position >= 0 && revision >= 0 && (!playing || mediaId != null))
            val mediaGeneration = if (json.has("media_generation")) strictLong(json, "media_generation").also { require(it >= 0) } else null
            val selectedAudioStream = if (!json.has("selected_audio_stream") || json.isNull("selected_audio_stream")) null else
                strictLong(json, "selected_audio_stream").also { require(it in 0..Int.MAX_VALUE.toLong()) }.toInt()
            val selectedAudioTrackOrdinal = if (!json.has("selected_audio_track_ordinal") || json.isNull("selected_audio_track_ordinal")) null else
                strictLong(json, "selected_audio_track_ordinal").also { require(it in 0..Int.MAX_VALUE.toLong()) }.toInt()
            require(selectedAudioTrackOrdinal == null || selectedAudioStream != null)
            // Do not coerce malformed route/clock state to "audio off". That can
            // let a follower act on an invalid external-audio session snapshot.
            val audioEnabled = sessionBoolean(json.has("audio_enabled"), json.opt("audio_enabled"), false)
            val clockValid = sessionBoolean(json.has("reference_clock_valid"), json.opt("reference_clock_valid"), !audioEnabled)
            val name = if (json.isNull("media_name")) null else json.optString("media_name").take(512)
            val obj = json.optJSONObject("seek_barrier")
            val barrier = obj?.let {
                val epoch = (it.get("epoch") as Number).toLong()
                val token = checkedId(it.getString("token"))
                val target = (it.get("target_seconds") as Number).toDouble()
                require(epoch > 0 && target.isFinite() && target >= 0 && target < 1.0e9 && mediaId != null && !playing)
                Barrier(epoch, token, target)
            }
            val error = if (json.isNull("seek_barrier_error")) null else json.getString("seek_barrier_error").take(128)
            val preloadRequired = json.optBoolean("preload_required", false)
            val preloadEpoch = if (preloadRequired) (json.get("preload_epoch") as Number).toLong() else 0L
            require(!preloadRequired || mediaId == null || preloadEpoch > 0)
            val preloadReady = json.optBoolean("preload_ready", false)
            val preloadError = if (json.isNull("preload_error")) null else json.optString("preload_error").take(128)
            val questAudioObject = if (json.isNull("quest_audio")) null else json.getJSONObject("quest_audio")
            val lifecycleObject = questAudioObject?.let {
                if (it.has("route_lifecycle")) it.getJSONObject("route_lifecycle") else null
            }
            val lifecycleOnly = lifecycleObject != null &&
                !questAudioObject.has("epoch") && !questAudioObject.has("session")
            require(lifecycleObject == null || lifecycleOnly)
            val questAudioLifecycle = if (lifecycleOnly) parseQuestAudioLifecycle(lifecycleObject!!) else null
            val questAudio = if (questAudioObject == null || lifecycleOnly) null else questAudioObject.let {
                QuestAudioId(strictLong(it, "epoch"), checkedId(it.getString("session"))).also { id -> require(id.epoch > 0) }
            }
            val phase = if (questAudio == null) null else questAudioObject!!.getString("phase").also {
                require(it in setOf("prepared", "landing", "await_attach", "playing"))
            }
            // Old silent servers omit mode. Unknown advertised modes fail closed.
            val audioMode = if (questAudio == null) null else questAudioObject!!.let {
                if (!it.has("mode")) "silent_capture_v1" else (it.get("mode") as? String).also { mode ->
                    require(mode == "silent_capture_v1" || mode == "live_pcm_51_v1")
                }
            }
            val leader = if (audioMode == "live_pcm_51_v1") questAudioObject!!.get("leader") as? Boolean ?: throw IllegalArgumentException("Invalid leader") else false
            val participant = if (audioMode == "live_pcm_51_v1") questAudioObject!!.get("participant") as? Boolean ?: throw IllegalArgumentException("Invalid participant") else false
            val liveStartTicket = if (questAudio == null ||
                !questAudioObject!!.has("live_start_ticket")) null else {
                require(audioMode == "live_pcm_51_v1")
                parseLiveStartTicket(questAudioObject.getJSONObject("live_start_ticket")).also {
                    require(it.routeEpoch == questAudio.epoch && it.routeSession == questAudio.session)
                }
            }
            val silentProbe = sessionBoolean(json.has("silent_pcm_probe"), json.opt("silent_pcm_probe"), false)
            val countdown = optionalClockSeconds(json, "scheduled_start_in")
            val sampledAt = optionalClockSeconds(json, "server_monotonic_seconds")
            val deadline = optionalClockSeconds(json, "scheduled_start_monotonic_seconds")
            require(sampledAt == null || silentProbe)
            if (deadline != null || (sampledAt != null && countdown != null)) {
                require(sampledAt != null && deadline != null && countdown != null && !playing &&
                    mediaId != null && barrier == null &&
                    kotlin.math.abs((deadline - sampledAt).coerceAtLeast(0.0) - countdown) < 0.001)
            }
            val audioDelayMs = if (json.has("audio_delay_ms") && !json.isNull("audio_delay_ms"))
                json.optInt("audio_delay_ms", 0).coerceIn(-500, 500) else 0
            val audioDelayUpdatedAtMs = if (json.has("audio_delay_updated_at_ms") && !json.isNull("audio_delay_updated_at_ms"))
                json.optLong("audio_delay_updated_at_ms", 0L).coerceAtLeast(0L) else 0L
            val autoCalibration = if (json.has("auto_calibration") && !json.isNull("auto_calibration"))
                parseAutoCalibration(json.getJSONObject("auto_calibration")) else null
            return Session(mediaId, position, playing, revision, audioEnabled, clockValid, name, barrier, error,
                preloadRequired, preloadEpoch, preloadReady, preloadError, questAudio, phase, audioMode, leader, participant,
                mediaGeneration,
                if (json.isNull("paused_seek_revision")) null else strictLong(json, "paused_seek_revision").also {
                    require(it in 1..revision && !playing && mediaId != null && barrier == null)
                }, silentProbe, countdown, sampledAt, deadline,
                sessionBoolean(json.has("silent_start_preparing"), json.opt("silent_start_preparing"), false).also {
                    require(!it || (silentProbe && !playing && countdown == null && barrier == null))
                }, liveStartTicket, selectedAudioStream, selectedAudioTrackOrdinal, questAudioLifecycle,
                audioDelayMs, audioDelayUpdatedAtMs, autoCalibration)
        }

        private fun parseAutoCalibration(json: JSONObject?): AutoCalibrationState? {
            if (json == null || !json.has("run_id")) return null
            val arr = json.optJSONArray("results")
            val results = buildList {
                if (arr != null) {
                    for (i in 0 until arr.length()) {
                        val item = arr.optJSONObject(i) ?: continue
                        add(
                            AutoCalibrationResultEntry(
                                headset = item.optString("headset", "H${i + 1}"),
                                ok = item.optBoolean("ok", false),
                                delayMs = if (item.has("delay_ms") && !item.isNull("delay_ms")) item.optInt("delay_ms") else null,
                                deltaMs = if (item.has("delta_ms") && !item.isNull("delta_ms")) item.optDouble("delta_ms") else null,
                                pulses = item.optInt("pulses", 0),
                                spreadMs = if (item.has("spread_ms") && !item.isNull("spread_ms")) item.optDouble("spread_ms") else null,
                                error = if (item.has("error") && !item.isNull("error")) item.optString("error") else null,
                            ),
                        )
                    }
                }
            }
            val retId = if (json.has("return_media_id") && !json.isNull("return_media_id"))
                json.optString("return_media_id").takeIf { it.isNotBlank() } else null
            val retPreload = if (json.has("return_preload") && !json.isNull("return_preload"))
                json.optBoolean("return_preload") else null
            return AutoCalibrationState(
                runId = json.getString("run_id"),
                active = json.optBoolean("active", false),
                phase = json.optString("phase", "idle"),
                index = json.optInt("index", 0),
                total = json.optInt("total", 0),
                targetSelf = json.optBoolean("target_self", false),
                results = results,
                returnMediaId = retId,
                returnPreload = retPreload,
            )
        }

        private fun parseQuestAudioLifecycle(json: JSONObject): QuestAudioLifecycle {
            val phase = checkedId(json.getString("phase"))
            val teardownPending = sessionBoolean(json.has("teardown_pending"),
                json.opt("teardown_pending"), false)
            val poisoned = sessionBoolean(json.has("poisoned"), json.opt("poisoned"), false)
            require(phase in setOf("idle", "preparing", "active", "revoking", "quarantined"))
            require(teardownPending == (phase == "revoking"))
            return QuestAudioLifecycle(phase, teardownPending, poisoned)
        }

        private fun parseLiveStartTicket(json: JSONObject): LiveStartTicketInfo {
            val routeEpoch = strictLong(json, "route_epoch")
            val routeSession = checkedId(json.getString("route_session"))
            val generation = strictLong(json, "generation")
            val phase = checkedId(json.getString("phase"))
            val clockDomain = json.getString("clock_domain_id")
            val deadline = if (json.isNull("deadline_monotonic_ns")) null else strictLong(json, "deadline_monotonic_ns")
            val armingDeadline = if (json.isNull("arming_deadline_monotonic_ns")) null
                else strictLong(json, "arming_deadline_monotonic_ns")
            require(routeEpoch > 0 && generation > 0 && phase in setOf("preparing", "scheduled", "released", "consumed",
                "revoking", "revoked", "quarantined"))
            require(Regex("[0-9a-f]{32}").matches(clockDomain))
            require(deadline == null || deadline > 0)
            require(armingDeadline == null || (deadline != null && armingDeadline > 0 && armingDeadline < deadline))
            require(phase != "preparing" || (deadline == null && armingDeadline == null))
            require(phase !in setOf("scheduled", "released", "consumed") || deadline != null)
            val committed = sessionBoolean(json.has("output_committed"), json.opt("output_committed"), false)
            require(!committed || phase == "consumed")
            return LiveStartTicketInfo(routeEpoch, routeSession, generation, phase, clockDomain,
                deadline, armingDeadline, committed)
        }

        internal data class LocalStartWindow(val earliestSeconds: Double, val latestSeconds: Double)

        /** Estimate progress from a committed silent-probe snapshot, not a reservation. */
        internal fun projectCommittedPosition(state: Session, sent: Double, received: Double, now: Double): Double? {
            if (!state.silentPcmProbe || !state.playing || state.serverMonotonicSeconds == null ||
                state.scheduledStartMonotonicSeconds != null || !sent.isFinite() || sent < 0 ||
                !received.isFinite() || !now.isFinite() || received - sent !in 0.0..0.2 ||
                now - received !in 0.0..0.25) return null
            return (state.position + (received - sent) / 2 + (now - received)).takeIf { it.isFinite() }
        }

        /** Bound the local deadline using the request/response interval, without assuming symmetric latency. */
        internal fun localStartWindow(state: Session, sentSeconds: Double, receivedSeconds: Double,
                                      maxRoundTripSeconds: Double = 0.2): LocalStartWindow? {
            val sample = state.serverMonotonicSeconds ?: return null
            val deadline = state.scheduledStartMonotonicSeconds ?: return null
            val roundTrip = receivedSeconds - sentSeconds
            if (!state.silentPcmProbe || state.playing || !sentSeconds.isFinite() || sentSeconds < 0 ||
                !maxRoundTripSeconds.isFinite() || maxRoundTripSeconds <= 0 ||
                !roundTrip.isFinite() || roundTrip < 0 || roundTrip > maxRoundTripSeconds) return null
            val remaining = deadline - sample
            // If the earliest possible deadline has already passed, do not arm.
            if (!remaining.isFinite() || remaining <= roundTrip) return null
            val earliest = sentSeconds + remaining
            val latest = receivedSeconds + remaining
            if (earliest <= receivedSeconds || !latest.isFinite()) return null
            return LocalStartWindow(earliest, latest)
        }

        private fun optionalClockSeconds(json: JSONObject, key: String): Double? {
            if (json.isNull(key)) return null
            require(json.get(key) is Number) { "Invalid session clock" }
            return (json.get(key) as Number).toDouble().also { require(it.isFinite() && it >= 0) }
        }

        internal fun sessionBoolean(present: Boolean, value: Any?, default: Boolean): Boolean {
            if (!present) return default
            require(value is Boolean) { "Invalid session boolean" }
            return value
        }

        internal fun safeQuestReservationRejection(path: String, status: Int, errorBody: String?): String? {
            if (path != "/api/v1/quest-audio/reserve-start" || status != 409) return null
            val serverError = runCatching { errorBody?.let { JSONObject(it).optString("error") } }.getOrNull()
            return when (serverError) {
                "live start reservation requires the route leader" -> "route_leader_required"
                "exact ready two-viewer route required for scheduled start" -> "scheduled_route_not_ready"
                "live start reservation still owned" -> "ticket_already_owned"
                "scheduled live ticket rejected readiness evidence" -> "ticket_readiness_rejected"
                "scheduled live reservation was revoked" -> "ticket_revoked"
                "scheduled live reservation is stale" -> "ticket_stale"
                else -> "other"
            }
        }

        private fun readBoundedErrorBody(conn: HttpURLConnection): String? = runCatching {
            val stream = conn.errorStream ?: return@runCatching null
            stream.bufferedReader(Charsets.UTF_8).use { reader ->
                val body = StringBuilder()
                val buffer = CharArray(512)
                while (true) {
                    val count = reader.read(buffer)
                    if (count < 0) break
                    body.append(buffer, 0, count)
                    if (body.length > 4096) break
                }
                body.toString().takeIf { it.length <= 4096 }
            }
        }.getOrNull()

        private fun request(origin: String, path: String, token: String?, body: JSONObject?,
                            readTimeout: Int = 1000,
                            open: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection },
                            clockFence: ClockExchangeFence? = null): JSONObject {
            val conn = open(origin + path)
            clockFence?.attach(conn)
            try {
                clockFence?.ensureActive()
                // Bound both requests so readiness leases are not routinely lost on slow links.
                conn.connectTimeout = 1000
                conn.readTimeout = readTimeout
                conn.instanceFollowRedirects = false
                conn.useCaches = false
                conn.setRequestProperty("Accept", "application/json")
                if (token != null) conn.setRequestProperty("Authorization", "Bearer $token")
                if (body != null) {
                    conn.requestMethod = "POST"
                    conn.doOutput = true
                    conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                    conn.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
                }
                val status = conn.responseCode
                clockFence?.ensureActive()
                if (status != 200) {
                    val errorBody = if (path == "/api/v1/quest-audio/reserve-start" && status == 409)
                        readBoundedErrorBody(conn) else null
                    throw HttpError(status, safeQuestReservationRejection(path, status, errorBody))
                }
                val text = conn.inputStream.bufferedReader(Charsets.UTF_8).use { reader ->
                    val out = StringBuilder()
                    val buffer = CharArray(4096)
                    while (true) {
                        val n = reader.read(buffer)
                        if (n < 0) break
                        out.append(buffer, 0, n)
                        require(out.length <= 1024 * 1024)
                    }
                    out.toString()
                }
                clockFence?.ensureActive()
                return JSONObject(text)
            } finally {
                if (clockFence == null) {
                    conn.disconnect()
                } else {
                    try {
                        clockFence.detach(conn)
                    } finally {
                        conn.disconnect()
                    }
                }
            }
        }
    }
}
