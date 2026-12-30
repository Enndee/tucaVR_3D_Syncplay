package com.tucavr.sync

/** Deduplicated, credential-free diagnostics for the live route's bootstrap seek. */
internal class LiveAudioLandingDiagnostics(private val emit: (String) -> Unit) {
    private var previousBarrier: String? = null
    private var previousResponse: String? = null
    private var previousSessionFailure: String? = null

    @Synchronized
    fun missingBarrier(phase: String, revision: Long) {
        emitIfChanged("live bootstrap barrier absent phase=$phase revision=$revision", Channel.BARRIER)
    }

    @Synchronized
    fun barrier(
        phase: String,
        revision: Long,
        epoch: Long,
        targetSeconds: Double,
        submission: String,
        requestAvailable: Boolean,
        landedSeconds: Double?,
        landingStatus: Int? = null,
    ) {
        val target = targetSeconds.toString()
        val landed = landedSeconds?.toString() ?: "none"
        val status = landingStatus?.toString() ?: "none"
        emitIfChanged(
            "live bootstrap barrier phase=$phase revision=$revision epoch=$epoch target=$target " +
                "submit=$submission request=$requestAvailable landed=$landed landing_status=$status",
            Channel.BARRIER,
        )
    }

    @Synchronized
    fun response(stage: String, accepted: Boolean, httpStatus: Int? = null, errorKind: String? = null) {
        val status = httpStatus?.toString() ?: "none"
        val error = errorKind ?: "none"
        emitIfChanged(
            "live bootstrap $stage accepted=$accepted http=$status error=$error",
            Channel.RESPONSE,
        )
    }

    @Synchronized
    fun sessionFailure(httpStatus: Int?, errorKind: String?) {
        val status = httpStatus?.toString() ?: "none"
        val error = errorKind ?: "unknown"
        emitIfChanged("live route session poll failed http=$status error=$error", Channel.SESSION_FAILURE)
    }

    private fun emitIfChanged(message: String, channel: Channel) {
        val previous = when (channel) {
            Channel.BARRIER -> previousBarrier
            Channel.RESPONSE -> previousResponse
            Channel.SESSION_FAILURE -> previousSessionFailure
        }
        if (previous == message) return
        when (channel) {
            Channel.BARRIER -> previousBarrier = message
            Channel.RESPONSE -> previousResponse = message
            Channel.SESSION_FAILURE -> previousSessionFailure = message
        }
        emit(message)
    }

    private enum class Channel { BARRIER, RESPONSE, SESSION_FAILURE }
}
