package com.tucavr

import android.app.ActivityManager
import android.app.NativeActivity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.hardware.display.DisplayManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.Settings
import android.text.Editable
import android.text.TextWatcher
import android.view.InputDevice
import android.view.MotionEvent
import android.view.Surface
import android.view.ViewGroup
import android.view.inputmethod.InputMethodManager
import android.widget.EditText
import android.widget.Toast
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import com.tucavr.browser.engine.VRBrowserController
import com.tucavr.browser.presentation.VRWebBrowserPresentation
import com.tucavr.chroma.PackedAlphaDetector
import com.tucavr.chroma.PassthroughMaskMode
import com.tucavr.debug.DebugTelemetryExporter
import com.tucavr.debug.VRLog
import com.tucavr.designsystem.KeyboardBinding
import com.tucavr.history.AppDatabase
import com.tucavr.history.PlaybackHistoryTracker
import com.tucavr.history.historyKey
import com.tucavr.navigation.PlaybackSource
import com.tucavr.network.Format3DPreferenceStore
import com.tucavr.network.FtpCredentialStore
import com.tucavr.network.LegacyCredentialMigrator
import com.tucavr.network.ServerCredentialStore
import com.tucavr.network.SftpCredentialStore
import com.tucavr.network.SmbCredentialStore
import com.tucavr.playlist.Playlist
import com.tucavr.playlist.PlaylistItem
import com.tucavr.playlist.PlaylistQueueManager
import com.tucavr.playlist.toPlaybackSource
import com.tucavr.sync.SyncClient
import com.tucavr.sync.SyncProtocol
import com.tucavr.sync.SharedServerClient
import com.tucavr.sync.AutoDelayCalibrator
import com.tucavr.sync.SyncTestAsset
import com.tucavr.sync.SharedClockSampler
import com.tucavr.sync.SharedMediaProxy
import com.tucavr.sync.SharedFollowerPolicy
import com.tucavr.sync.SharedReadinessPolicy
import com.tucavr.sync.SharedPreloadCache
import com.tucavr.sync.CorruptPreloadEntryException
import com.tucavr.sync.SharedPreloadRetry
import com.tucavr.sync.BarrierOwners
import com.tucavr.sync.BarrierOwnerGate
import com.tucavr.sync.DebugSharedAutoJoin
import com.tucavr.sync.LiveRoutePolicy
import com.tucavr.sync.LiveRouteShutdownResult
import com.tucavr.sync.stopLiveRouteAndReleaseMute
import com.tucavr.sync.LiveAudioDebugFiles
import com.tucavr.sync.LiveAudioLandingDiagnostics
import com.tucavr.sync.LiveStartClockPolicyStore
import com.tucavr.sync.SilentAttachFence
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer
import java.nio.charset.CodingErrorAction

class VRActivity : NativeActivity() {
    private val barrierGate = BarrierOwners.gate
    private lateinit var barrierOwner: BarrierOwnerGate.Owner
    private var sharedClient: SharedServerClient? = null
    private val sharedClockSampler by lazy { SharedClockSampler(syncScope) }
    private var sharedClockSamplerBinding: Long? = null
    private var sharedProxy: SharedMediaProxy? = null
    private var sharedPoll: Job? = null
    private var sharedPlaying = false
    private var sharedMediaId: String? = null
    private var sharedOpenedGeneration: Long? = null
    private var sharedOpenedAudioStream: Int? = null
    private var sharedSourcePath: String? = null
    private var sharedPreloadMode = false
    private var autoCalibActiveRunTurn: String? = null
    private var autoCalibCompletedRunId: String? = null
    private var autoCalibRecordJob: Job? = null
    private var autoCalibSavedStreamVolume: Int? = null
    private var pendingAutoCalibAfterPermission = false
    private var lastAutoCalibReturnMediaId: String? = null
    private var lastAutoCalibReturnPreload: Boolean = true
    @Volatile private var pendingServerPreloadMode: Boolean? = null
    @Volatile private var pendingServerPreloadModeUntilMs = 0L
    private var sharedPreloadJob: Job? = null
    private var sharedPreloadId: String? = null
    private var sharedPreloadEpoch = 0L
    private var sharedPreloadResult: File? = null
    private var sharedPreloadIdentity: SharedServerClient.Identity? = null
    private var sharedPreloadOpened = false
    private var sharedPreloadOpenRequest = 0L
    private var sharedStreamingOpenRequest = 0L
    private var silentPreloadRequest = 0L
    private var silentQuestLease: SharedServerClient.QuestAudioLease? = null
    private var silentQuestStarted = false
    private var silentQuestOpening = false
    private var silentQuestOpenDeadline = 0L
    private var silentQuestLandingRequest = 0L
    private val silentQuestAttachFence = SilentAttachFence()
    private var liveQuestId: SharedServerClient.QuestAudioId? = null
    private var liveQuestMedia: String? = null
    private var liveQuestPreload = 0L
    private var liveQuestArmed = false
    private var liveQuestMutedTicketGeneration: Long? = null
    private var liveQuestCommitted = false
    private var liveQuestSenderAttached = false
    private var liveQuestLanding = 0L
    private val liveAudioLandingDiagnostics = LiveAudioLandingDiagnostics {
        android.util.Log.i("SharedAudioDiag", it)
    }

    private fun liveQuestOptedIn(): Boolean = LiveAudioDebugFiles.isOptedIn(filesDir)

    /** No clock tolerances are shipped as guesses; the opt-in debug policy is explicit. */
    private fun scheduledLiveStartClockPolicy(): SharedServerClient.LiveStartClockPolicy? =
        LiveStartClockPolicyStore.load(filesDir)

    fun isLiveAudioDebugConsentEnabled(): Boolean =
        isDebuggable && LiveAudioDebugFiles.isOptedIn(filesDir)

    fun hasLiveAudioStartClockPolicy(): Boolean =
        isDebuggable && LiveAudioDebugFiles.hasClockPolicy(filesDir)

    fun setLiveAudioDebugConsent(enabled: Boolean): Boolean =
        isDebuggable && LiveAudioDebugFiles.setConsent(filesDir, enabled)

    fun requestLiveAudioForNextSharedSession(): Boolean =
        isDebuggable && LiveAudioDebugFiles.requestStart(filesDir)

    fun openLiveAudioClockPolicyPicker() {
        if (!isDebuggable || !BuildConfig.DEBUG) return
        val intent =
            Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                addCategory(Intent.CATEGORY_OPENABLE)
                type = "application/json"
            }
        startActivityForResult(intent, PICK_LIVE_CLOCK_POLICY_REQUEST_CODE)
    }

    private fun stopLiveQuest(
        client: SharedServerClient?,
        id: SharedServerClient.QuestAudioId?,
        reason: String = "lifecycle",
    ) {
        android.util.Log.w("SharedAudioDiag", "stop live route reason=$reason")
        liveQuestId = null
        liveQuestArmed = false
        liveQuestMutedTicketGeneration = null
        liveQuestCommitted = false
        liveQuestSenderAttached = false
        liveQuestLanding = 0L
        // Invalidate locally before notifying the server; mute remains latched.
        nativeCancelLabAudio()
        if (client != null && id != null) syncScope.launch(Dispatchers.IO) {
            when (stopLiveRouteAndReleaseMute(
                stopRemote = { client.unavailableLiveQuestAudio(id) },
                releaseNativeMute = {
                    nativeReleaseRouteMuteAfterRemoteStop(id.epoch, id.session, id.session) == 1
                },
            )) {
                LiveRouteShutdownResult.REMOTE_STOP_NOT_ACKNOWLEDGED ->
                    android.util.Log.w("SharedAudioDiag", "live_cancel_not_acknowledged_mute_retained")
                LiveRouteShutdownResult.NATIVE_MUTE_RELEASE_REJECTED ->
                    android.util.Log.w("SharedAudioDiag", "live_cancel_ack_mute_release=false")
                LiveRouteShutdownResult.NATIVE_MUTE_RELEASED ->
                    android.util.Log.i("SharedAudioDiag", "live_cancel_ack_mute_release=true")
            }
        }
    }

    private suspend fun acknowledgeLiveQuestArmed(
        client: SharedServerClient,
        id: SharedServerClient.QuestAudioId,
        observed: SharedServerClient.Session,
    ): Result<Unit> {
        val observedGeneration = observed.liveStartTicket?.generation
        var firstRetryAttempted = false
        var secondRetryAttempted = false
        var refreshBlockReason = 0
        val result = runCatching {
            withContext(Dispatchers.IO) {
                try {
                    client.armedLiveQuestAudio(id, observedGeneration)
                } catch (conflict: SharedServerClient.HttpError) {
                    if (conflict.status != 409) throw conflict
                    val current = try {
                        client.session()
                    } catch (cancelled: kotlinx.coroutines.CancellationException) {
                        throw cancelled
                    } catch (refreshError: Exception) {
                        android.util.Log.w("SharedAudioDiag",
                            "armed conflict refresh failed kind=${refreshError.javaClass.simpleName}")
                        conflict.addSuppressed(refreshError)
                        throw conflict
                    }
                    refreshBlockReason = LiveRoutePolicy.armedAcknowledgementRetryBlockReason(
                        id, observed.mediaId, observed.preloadEpoch, observedGeneration, current)
                    android.util.Log.i("SharedAudioDiag",
                        "armed conflict snapshot route_active=${current.questAudio != null} " +
                            "phase=${current.questAudioPhase ?: "none"} participant=${current.questAudioParticipant} " +
                            "observed_generation=${observedGeneration ?: 0L} " +
                            "current_generation=${current.liveStartTicket?.generation ?: 0L} " +
                            "block_reason=$refreshBlockReason")
                    if (refreshBlockReason != 0) {
                        throw conflict
                    }
                    firstRetryAttempted = true
                    val retryGeneration = current.liveStartTicket?.generation
                    try {
                        client.armedLiveQuestAudio(id, retryGeneration)
                    } catch (retryConflict: SharedServerClient.HttpError) {
                        if (retryConflict.status != 409) throw retryConflict
                        val latest = try {
                            client.session()
                        } catch (cancelled: kotlinx.coroutines.CancellationException) {
                            throw cancelled
                        } catch (refreshError: Exception) {
                            android.util.Log.w("SharedAudioDiag",
                                "armed second conflict refresh failed kind=${refreshError.javaClass.simpleName}")
                            retryConflict.addSuppressed(refreshError)
                            throw retryConflict
                        }
                        refreshBlockReason = LiveRoutePolicy.armedAcknowledgementRetryBlockReason(
                            id, observed.mediaId, observed.preloadEpoch, retryGeneration, latest)
                        val canRetryWithFreshTicket =
                            LiveRoutePolicy.canRetryArmedAcknowledgementWithFreshTicket(
                                id, observed.mediaId, observed.preloadEpoch, retryGeneration, latest)
                        android.util.Log.i("SharedAudioDiag",
                            "armed second conflict snapshot route_active=${latest.questAudio != null} " +
                                "phase=${latest.questAudioPhase ?: "none"} participant=${latest.questAudioParticipant} " +
                                "retry_generation=${retryGeneration ?: 0L} " +
                                "current_generation=${latest.liveStartTicket?.generation ?: 0L} " +
                                "block_reason=$refreshBlockReason fresh_ticket=$canRetryWithFreshTicket")
                        if (!canRetryWithFreshTicket) {
                            throw retryConflict
                        }
                        secondRetryAttempted = true
                        val finalGeneration = latest.liveStartTicket!!.generation
                        android.util.Log.i("SharedAudioDiag",
                            "armed acknowledgement retry attempt=3 generation=$finalGeneration")
                        client.armedLiveQuestAudio(id, finalGeneration)
                    }
                }
            }
        }
        if (secondRetryAttempted) syncPath(403, 18)
        else if (firstRetryAttempted) syncPath(403, 17)
        else if (refreshBlockReason != 0) syncPath(403, 17 + refreshBlockReason)
        return result
    }

    private val sharedPreloadRetry = SharedPreloadRetry()
    @Volatile private var preloadStatus = "Idle"
    private val preloadCache by lazy { SharedPreloadCache(File(getExternalFilesDir(null) ?: filesDir, "SharedPreload")) }

    internal fun setSharedPreloadMode(enabled: Boolean) {
        if (sharedPreloadMode == enabled) return
        sharedPreloadMode = enabled
        pendingServerPreloadMode = enabled
        pendingServerPreloadModeUntilMs = android.os.SystemClock.elapsedRealtime() + 5_000L
        val active = sharedClient ?: return
        syncScope.launch(Dispatchers.IO) {
            try {
                runCatching {
                    val st = active.session()
                    if (st.preloadRequired != enabled) {
                        val res = runCatching {
                            active.update(
                                expectedRevision = st.revision,
                                preloadRequired = enabled,
                                readinessRequired = false,
                            )
                        }
                        if (res.exceptionOrNull() is SharedServerClient.HttpError &&
                            (res.exceptionOrNull() as SharedServerClient.HttpError).status == 409) {
                            val fresh = active.session()
                            if (fresh.preloadRequired != enabled) {
                                active.update(
                                    expectedRevision = fresh.revision,
                                    preloadRequired = enabled,
                                    readinessRequired = false,
                                )
                            }
                        }
                    }
                }
            } finally {
                if (pendingServerPreloadMode == enabled) {
                    pendingServerPreloadMode = null
                }
            }
            withContext(Dispatchers.Main) {
                if (sharedClient === active) joinSharedSession(active)
            }
        }
    }
    private fun cancelSharedLabAudio() {
        if (liveQuestId != null || silentQuestLease != null) {
            android.util.Log.w("SharedAudioDiag",
                "cancel shared route live_id=${liveQuestId != null} lease=${silentQuestLease != null}")
        }
        if (liveQuestId != null) stopLiveQuest(sharedClient, liveQuestId, "shared_audio_cancel")
        silentQuestAttachFence.invalidate()
        val lease = silentQuestLease
        val client = sharedClient
        silentQuestLease = null
        silentQuestStarted = false
        silentQuestOpening = false
        silentQuestOpenDeadline = 0L
        silentQuestLandingRequest = 0L
        if (sharedLabAudioArmed) {
            nativeCancelLabAudio()
            sharedLabAudioArmed = false
            ++labStatusGeneration
        }
        if (lease != null && client != null) {
            CoroutineScope(Dispatchers.IO).launch {
                val stopped = runCatching { client.cancelSilentQuestAudio(lease.id) }
                if (stopped.isSuccess) {
                    val released = nativeReleaseRouteMuteAfterRemoteStop(lease.id.epoch, lease.id.session, lease.source) == 1
                    android.util.Log.i("SharedAudioDiag", "silent_cancel_ack_mute_release=$released")
                } else {
                    android.util.Log.w("SharedAudioDiag", "silent_cancel_not_acknowledged_mute_retained")
                }
            }
        }
    }
    internal fun cancelSharedPreload() {
        cancelSharedLabAudio()
        if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
        if (sharedStreamingOpenRequest > 0L) nativePausePreloaded(sharedStreamingOpenRequest)
        sharedStreamingOpenRequest = 0L
        sharedPreloadRetry.cancel()
        sharedPreloadJob?.cancel(); sharedPreloadJob = null
        sharedPreloadResult = null; sharedPreloadIdentity = null; sharedPreloadOpened = false; sharedPreloadOpenRequest = 0L; sharedOpenedAudioStream = null; preloadStatus = "Cancelled"
    }
    internal fun sharedPreloadStatus(): String = preloadStatus
    internal fun isSharedPreloadMode(): Boolean = sharedPreloadMode
    internal fun isSharedPlaybackActive(): Boolean = sharedClient != null
    internal fun sharedPreloadFiles(): List<File> = preloadCache.files()
    internal fun deleteSharedPreload(file: File): Boolean = preloadCache.delete(file)
    internal fun sharedPreloadCacheSummary(): Pair<Int, Long> {
        val list = preloadCache.files()
        var bytes = 0L
        for (f in list) bytes += f.length()
        return list.size to bytes
    }
    internal fun clearSharedPreloadCache(): Pair<Int, Int> {
        var deleted = 0
        var failed = 0
        for (file in preloadCache.files()) {
            if (preloadCache.delete(file)) deleted++ else failed++
        }
        return deleted to failed
    }
    private fun sharedSourceMatches(): Boolean = when (val source = currentPlaybackSource) {
        is PlaybackSource.Http -> source.url == sharedSourcePath
        is PlaybackSource.LocalFile -> source.path == sharedSourcePath
        else -> false
    }

    private fun syncPath(code: Int, value: Int = 0) {
        if (isDebuggable) nativeSyncDiagnostic(code, value)
    }

    internal fun currentSharedClient(): SharedServerClient? = sharedClient
    internal fun currentSharedOrigin(): String? = sharedClient?.serverOrigin()
    internal fun markUserSelectedMedia(mediaId: String) {
        dismissedSharedMediaId = null
        pendingStopMediaId = null
        pendingStopUntilMs = 0L
        syncTestDismissedForPlay = false
        pendingUserSelectMediaId = mediaId
    }

    internal fun notifySharedConnectionChanged() {
        runOnUiThread {
            presentation?.refreshSidebar()
            controlsPresentation?.updatePlaylistVisibility()
        }
    }

    internal fun disconnectSharedSession() {
        val old = sharedClient
        sharedPoll?.cancel()
        sharedPoll = null
        sharedClockSamplerBinding?.let(sharedClockSampler::stop)
        sharedClockSamplerBinding = null
        cancelSharedLabAudio()
        cancelSharedPreload()
        sharedPreloadId = null
        sharedPreloadEpoch = 0L
        sharedPreloadRetry.reset()
        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
        sharedProxy?.close()
        sharedProxy = null
        sharedSourcePath = null
        sharedMediaId = null
        sharedClient = null
        pendingServerPreloadMode = null
        pendingUserSelectMediaId = null
        pendingSyncTestAutoStartMediaId = null
        notifySharedConnectionChanged()
        if (old != null) {
            syncScope.launch(Dispatchers.IO) { runCatching { old.leave() } }
        }
    }

    internal fun resumeSharedAfterSelection(client: SharedServerClient) {
        val sourceChanged = sharedSourcePath != null && !sharedSourceMatches()
        if (SharedFollowerPolicy.rejoinAfterSelection(sharedClient === client, sharedClient != null, sharedPoll?.isActive == true, sourceChanged)) {
            joinSharedSession(client)
        }
    }

    internal fun joinSharedSession(client: SharedServerClient, binding: DebugSharedAutoJoin.Command? = null) {
        val barrierSession = barrierGate.startSession(barrierOwner) ?: return
        syncPath(100)
        syncClient.stop()
        syncBase = null
        sharedPoll?.cancel()
        sharedClockSamplerBinding?.let(sharedClockSampler::stop)
        var clockSamplerBinding = sharedClockSampler.start(client)
        sharedClockSamplerBinding = clockSamplerBinding
        cancelSharedPreload()
        sharedPreloadId = null
        sharedPreloadEpoch = 0L
        sharedPreloadRetry.reset()
        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
        sharedProxy?.close()
        sharedProxy = null
        sharedSourcePath = null
        sharedClient = client
        sharedMediaId = null
        notifySharedConnectionChanged()
        sharedPoll = syncScope.launch {
            var lastSeek = 0L
            var lastStreamingServerRev = -1L
            var lastStreamingServerPos = Double.NaN
            var fastPollAutoCalib = false
            var fastRouteHandshake = false
            var submittedPausedSeek: Long? = null
            var scheduledTicketGeneration: Long? = null
            var scheduledTicketCompletedGeneration: Long? = null
            var scheduledStartRequest = 0L
            var scheduledStartWindow: SharedServerClient.ClientMonotonicDeadlineWindowNs? = null
            var scheduledStartNativeArmed = false
            var scheduledStartReadySent = false
            var silentLanding: Pair<Long, Long>? = null // preload request to native landing request
            var lastSuccess = android.os.SystemClock.elapsedRealtime()
            var nextAutoRejoinAttemptAtMs = 0L
            var autoRejoinBackoffMs = 1_000L
            var autoRejoinDenied = false
            var lastBarrierError: String? = null
            var reportedLocalBarrierFailure: SharedServerClient.Barrier? = null
            var lastLiveStartMarkerDiagnostic: String? = null
            var lastAttachReadinessFailureLogMs = 0L
            var consecutivePlayingAckFailures = 0
            var firstPlayingAckFailureAtMs = 0L
            while (isActive) {
                if (!barrierGate.current(barrierSession)) break
                syncPath(101)
                val currentProxy = sharedProxy
                if (sharedSourcePath != null && !sharedSourceMatches()) {
                    syncPath(102)
                    currentProxy?.close(); cancelSharedPreload()
                    sharedProxy = null; sharedClient = null; sharedMediaId = null; sharedSourcePath = null
                    notifySharedConnectionChanged()
                    sharedClockSampler.stop(clockSamplerBinding)
                    if (sharedClockSamplerBinding == clockSamplerBinding) sharedClockSamplerBinding = null
                    break
                }
                val start = android.os.SystemClock.elapsedRealtime()
                val sessionResult = runCatching { withContext(Dispatchers.IO) { client.session() } }
                val state = sessionResult.getOrNull()
                val received = android.os.SystemClock.elapsedRealtime()
                if (!isActive || sharedClient !== client || !barrierGate.current(barrierSession)) { syncPath(103); break }
                if (sharedSourcePath != null && !sharedSourceMatches()) {
                    syncPath(104)
                    currentProxy?.close(); cancelSharedPreload()
                    sharedProxy = null; sharedClient = null; sharedMediaId = null; sharedSourcePath = null
                    notifySharedConnectionChanged()
                    sharedClockSampler.stop(clockSamplerBinding)
                    if (sharedClockSamplerBinding == clockSamplerBinding) sharedClockSamplerBinding = null
                    break
                }
                val now = android.os.SystemClock.elapsedRealtime()
                val authStatus = (sessionResult.exceptionOrNull() as? SharedServerClient.HttpError)?.status
                val routeActive = liveQuestId != null || silentQuestLease != null || sharedLabAudioArmed
                if (state == null && (liveQuestId != null || silentQuestLease != null)) {
                    liveAudioLandingDiagnostics.sessionFailure(
                        authStatus,
                        sessionResult.exceptionOrNull()?.javaClass?.simpleName,
                    )
                }
                val canNormalAutoRejoin =
                    binding == null &&
                        authStatus == 401 &&
                        now >= nextAutoRejoinAttemptAtMs
                if (state == null && !autoRejoinDenied &&
                    (DebugSharedAutoJoin.mayRecoverAfterUnauthorized(
                        debugBuild = BuildConfig.DEBUG,
                        command = binding,
                        httpStatus = authStatus,
                        preloadMode = sharedPreloadMode,
                        locallyPlaying = sharedPlaying,
                        routeActive = routeActive,
                        backoffElapsed = now >= nextAutoRejoinAttemptAtMs,
                    ) || canNormalAutoRejoin)) {
                    nextAutoRejoinAttemptAtMs = now + autoRejoinBackoffMs
                    autoRejoinBackoffMs = (autoRejoinBackoffMs * 2).coerceAtMost(30_000L)
                    if (canNormalAutoRejoin && routeActive) {
                        cancelSharedLabAudio()
                    }
                    val rejoined = runCatching {
                        withContext(Dispatchers.IO) {
                            if (binding != null) {
                                binding.joinBoundPausedSession()
                            } else {
                                SharedServerClient.join(client.serverOrigin(), "tucaVR Quest", allowInsecureHttp = true)
                            }
                        }
                    }
                    val replacement = rejoined.getOrNull()
                    if (replacement != null && isActive && sharedClient === client &&
                        barrierGate.current(barrierSession)) {
                        android.util.Log.i(
                            "SharedAudioDiag",
                            if (binding != null) "Rejoined the bound paused session after server restart"
                            else "Auto-rejoined server after restart origin=${client.serverOrigin()}",
                        )
                        joinSharedSession(replacement, binding)
                        return@launch
                    } else if (replacement != null) {
                        runCatching { withContext(Dispatchers.IO) { replacement.leave() } }
                        break
                    } else {
                        val recoveryError = rejoined.exceptionOrNull()
                        if ((recoveryError as? SharedServerClient.HttpError)?.status == 403) {
                            autoRejoinDenied = true
                            preloadStatus = "Server restart requires a new pairing"
                        }
                        android.util.Log.w("SharedAudioDiag", "Automatic server rejoin failed: ${recoveryError?.message}")
                    }
                }
                if (BuildConfig.DEBUG) {
                    val qaFile = File(filesDir, "debug_qa_action.cmd")
                    if (qaFile.isFile) {
                        val cmd = runCatching { qaFile.readText().trim() }.getOrDefault("")
                        qaFile.delete()
                        android.util.Log.i("SharedAudioDiag", "debug_qa_action=$cmd")
                        runOnUiThread {
                            when {
                                cmd == "auto_calib" -> startAutoDelayCalibration()
                                cmd == "sync_test" -> launchSoundSyncTest()
                                cmd == "exit_sync" -> exitSyncTestToMenu()
                                cmd == "stop_video" -> stopPlayback()
                                cmd == "toggle_play" -> requestPlaybackToggle()
                                cmd.startsWith("seek:") -> cmd.removePrefix("seek:").toFloatOrNull()?.let { requestPlaybackSeek(it) }
                            }
                        }
                    }
                }
                if (state != null) {
                    if (state.questAudioMode == "live_pcm_51_v1" && state.questAudio != null &&
                        (!liveQuestOptedIn() || !state.questAudioParticipant)) {
                        val unavailableRoute = state.questAudio
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                        if (unavailableRoute != null) {
                            stopLiveQuest(client, unavailableRoute, "client_not_participating")
                        }
                        delay(250)
                        continue
                    }
                    if (liveQuestId != null && !LiveRoutePolicy.keep(
                            state.questAudio == liveQuestId && state.questAudioMode == "live_pcm_51_v1" &&
                                state.mediaId == liveQuestMedia && state.preloadEpoch == liveQuestPreload,
                            liveQuestOptedIn(), state.preloadReady, liveQuestArmed)) {
                        val idMatches = state.questAudio == liveQuestId
                        val modeMatches = state.questAudioMode == "live_pcm_51_v1"
                        val mediaMatches = state.mediaId == liveQuestMedia
                        val preloadMatches = state.preloadEpoch == liveQuestPreload
                        val keepMask = (if (idMatches && modeMatches && mediaMatches && preloadMatches) 1 else 0) or
                            (if (liveQuestOptedIn()) 2 else 0) or
                            (if (state.preloadReady) 4 else 0) or
                            (if (liveQuestArmed) 8 else 0)
                        syncPath(405, keepMask)
                        val bindingMask = (if (idMatches) 1 else 0) or (if (modeMatches) 2 else 0) or
                            (if (mediaMatches) 4 else 0) or (if (preloadMatches) 8 else 0)
                        syncPath(406, bindingMask)
                        syncPath(403, 1)
                        stopLiveQuest(client, liveQuestId)
                        cancelSharedLabAudio()
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        continue
                    }
                    if (binding != null && !binding.matchesDuringSession(state)) {
                        syncPath(403, 2)
                        cancelSharedLabAudio()
                        if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        cancelSharedPreload()
                        sharedProxy?.close()
                        sharedProxy = null; sharedClient = null; sharedMediaId = null; sharedSourcePath = null
                        notifySharedConnectionChanged()
                        sharedClockSampler.stop(clockSamplerBinding)
                        if (sharedClockSamplerBinding == clockSamplerBinding) sharedClockSamplerBinding = null
                        android.util.Log.w("DebugSharedAutoJoin", "Session binding changed; disconnected")
                        break
                    }
                    if (!barrierGate.observe(barrierSession, state.revision, state.barrier)) {
                        delay(250)
                        continue
                    }
                    syncPath(105)
                    lastSuccess = now
                    val activeLease = silentQuestLease
                    if (activeLease != null) {
                        val routeMatches = state.questAudio == activeLease.id
                        val mediaMatches = state.mediaId == activeLease.mediaId
                        val preloadMatches = state.preloadEpoch == activeLease.preloadEpoch
                        val ticket = state.liveStartTicket
                        val ticketMatchesLease = ticket != null &&
                            ticket.routeEpoch == activeLease.id.epoch &&
                            ticket.routeSession == activeLease.id.session
                        val livePlaybackAuthorized = LiveRoutePolicy.isAuthorizedLivePlayback(
                            routeMatches = routeMatches,
                            questAudioMode = state.questAudioMode,
                            questAudioPhase = state.questAudioPhase,
                            ticketMatchesRoute = ticketMatchesLease,
                            ticketPhase = ticket?.phase,
                            ticketGeneration = ticket?.generation,
                            scheduledGeneration = scheduledTicketGeneration,
                            completedGeneration = scheduledTicketCompletedGeneration,
                            liveQuestArmed = liveQuestArmed,
                            liveQuestSenderAttached = liveQuestSenderAttached,
                        )
                        if (livePlaybackAuthorized && silentQuestOpening) {
                            silentQuestOpening = false
                            silentQuestStarted = true
                        }
                        val unexpectedPlayback = !silentQuestStarted && !livePlaybackAuthorized && state.playing
                        val openingTimedOut = silentQuestOpening && !livePlaybackAuthorized && now >= silentQuestOpenDeadline
                        val exportStatus = if (sharedLabAudioArmed) nativeEncodedAudioExportStatus() else 0
                        val exportFailed = sharedLabAudioArmed && exportStatus == 5
                        if (!routeMatches || !mediaMatches || !preloadMatches || unexpectedPlayback ||
                            openingTimedOut || exportFailed) {
                            android.util.Log.w("SharedAudioDiag",
                                "active route guard route_match=$routeMatches media_match=$mediaMatches " +
                                    "preload_match=$preloadMatches unexpected_play=$unexpectedPlayback " +
                                    "opening_timeout=$openingTimedOut export_status=$exportStatus")
                            if (state.autoCalibration?.active == true && state.autoCalibration.targetSelf && openingTimedOut) {
                                runOnUiThread {
                                    controlsPresentation?.updateSyncTestDelay(
                                        nativeSyncCalibrationStep(0),
                                        "Auto calibrate timed out waiting for Denon 5.1 route — retry",
                                    )
                                }
                            }
                            syncPath(403, 3)
                            cancelSharedLabAudio()
                        }
                    }
                    sharedPlaying = state.playing
                    // Per-headset audio delay: never overwrite this headset's calibrated delay with another headset's.
                    val isSyncTestClip = SyncTestAsset.isCalibrationClip(state.mediaName)
                    if (state.playing && isSyncTestClip && !syncTestOverlayActive && !syncTestDismissedForPlay && dismissedSharedMediaId != state.mediaId) {
                        runOnUiThread {
                            setSyncTestOverlayActive(true, "Right Joystick ← / → (±10 ms) — this headset")
                        }
                    } else if (!state.playing) {
                        syncTestDismissedForPlay = false
                    }
                    // Drive sequential multi-headset automatic chirp delay calibration.
                    val autoCalib = state.autoCalibration
                    fastRouteHandshake = state.questAudioPhase in setOf("landing", "await_attach")
                    fastPollAutoCalib =
                        autoCalib?.active == true ||
                            fastRouteHandshake ||
                            pendingSyncTestAutoStartMediaId != null
                    if (autoCalib != null && autoCalib.active) {
                        dismissedSharedMediaId = null
                        val turnKey = "${autoCalib.runId}:${autoCalib.index}"
                        if (autoCalib.targetSelf) {
                            if (autoCalibActiveRunTurn != turnKey || autoCalibRecordJob?.isActive == true) {
                                nativeSetAutoCalibMode(1)
                            }
                            if (SyncTestAsset.isChirpClip(state.mediaName)) {
                                if (!state.playing && autoCalib.index > 0 &&
                                    state.questAudio == null && state.questAudioPhase == null && !state.audioEnabled &&
                                    silentQuestLease == null &&
                                    pendingSyncTestAutoStartMediaId != state.mediaId && autoCalibActiveRunTurn != turnKey) {
                                    pendingSyncTestAutoStartMediaId = state.mediaId
                                    runOnUiThread {
                                        controlsPresentation?.updateSyncTestDelay(
                                            nativeSyncCalibrationStep(0),
                                            "Auto Calibrating ${autoCalib.index + 1}/${autoCalib.total} — preparing…",
                                        )
                                    }
                                } else if (state.playing && autoCalibActiveRunTurn != turnKey) {
                                    autoCalibActiveRunTurn = turnKey
                                    runActiveAutoCalibrationCapture(client, autoCalib)
                                }
                            }
                        } else {
                            // Never let a passive headset accidentally start a Denon 5.1 route for another headset's turn.
                            pendingSyncTestAutoStartMediaId = null
                            nativeSetAutoCalibMode(2)
                            runOnUiThread {
                                controlsPresentation?.updateSyncTestDelay(
                                    nativeSyncCalibrationStep(0),
                                    "Auto Calibrating ${autoCalib.index + 1}/${autoCalib.total} — stay quiet…",
                                )
                            }
                        }
                    } else {
                        if (autoCalibActiveRunTurn != null) {
                            autoCalibRecordJob?.cancel()
                            autoCalibRecordJob = null
                            autoCalibActiveRunTurn = null
                        }
                        restoreVolumeAfterAutoCalib()
                        nativeSetAutoCalibMode(0)
                        if (autoCalib != null && autoCalib.phase == "completed" && autoCalibCompletedRunId != autoCalib.runId) {
                            autoCalibCompletedRunId = autoCalib.runId
                            val summary = autoCalib.results.joinToString(" · ") { r ->
                                if (r.ok && r.delayMs != null) "${r.headset}: ${r.delayMs} ms (${r.pulses}/3)"
                                else "${r.headset}: failed"
                            }.ifEmpty { "Auto calibration complete" }
                            runOnUiThread {
                                controlsPresentation?.updateSyncTestDelay(nativeSyncCalibrationStep(0), "Auto: $summary")
                            }
                            val retId = autoCalib.returnMediaId ?: lastAutoCalibReturnMediaId
                            val retPreload = autoCalib.returnPreload ?: lastAutoCalibReturnPreload
                            if (retId != null && SyncTestAsset.isChirpClip(state.mediaName) && autoCalib.results.any { it.ok }) {
                                syncScope.launch(Dispatchers.IO) {
                                    runCatching {
                                        val st = client.session()
                                        if (SyncTestAsset.isChirpClip(st.mediaName)) {
                                            client.selectMedia(retId, retPreload, st)
                                        }
                                    }
                                }
                            }
                        }
                    }
                    val pendingMode = pendingServerPreloadMode
                    if (pendingMode != null && (state.preloadRequired == pendingMode || now >= pendingServerPreloadModeUntilMs)) {
                        pendingServerPreloadMode = null
                    }
                    // Automatically follow the server's authoritative playback mode (Streaming <-> Preloaded)
                    // so both headsets always stay in sync even when changed from only one headset.
                    if (pendingServerPreloadMode == null && state.mediaId != null && state.preloadRequired != sharedPreloadMode) {
                        val targetMode = state.preloadRequired
                        android.util.Log.i("SharedAudioDiag", "following server playback mode preload=$sharedPreloadMode -> $targetMode")
                        sharedPreloadMode = targetMode
                        if (!targetMode) {
                            cancelSharedPreload()
                            sharedPreloadId = null
                            sharedPreloadEpoch = 0L
                            sharedPreloadRetry.reset()
                        } else {
                            cancelSharedPreload()
                            sharedPreloadId = null
                            sharedPreloadEpoch = 0L
                            sharedPreloadRetry.reset()
                            if (sharedStreamingOpenRequest > 0L) {
                                nativePausePreloaded(sharedStreamingOpenRequest)
                                sharedStreamingOpenRequest = 0L
                            }
                        }
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        if (sharedProxy != null) nativeStopVideo()
                        sharedProxy?.close()
                        sharedProxy = null
                        sharedSourcePath = null
                        sharedMediaId = null
                        delay(100)
                        continue
                    }
                    if (state.silentPcmProbe && !sharedPreloadMode) {
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        delay(250)
                        continue
                    }
                    if (sharedPreloadMode) {
                        if (!state.preloadRequired || state.mediaId == null) {
                            syncPath(403, 4)
                            cancelSharedLabAudio()
                            if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                            sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                            if (!state.preloadRequired) preloadStatus = "Server preload gate not enabled; select media in preloaded mode"
                            delay(1000)
                            continue
                        }
                        if (sharedPreloadEpoch != state.preloadEpoch) {
                            syncPath(403, 5)
                            cancelSharedPreload(); sharedPreloadId = null; sharedPreloadEpoch = state.preloadEpoch
                            sharedPreloadRetry.reset()
                            sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                            sharedMediaId = null
                        }
                        val matchesPreloadSource = sharedPreloadResult != null && sharedMediaId == state.mediaId &&
                            sharedSourcePath == sharedPreloadResult?.absolutePath && sharedSourceMatches()
                        if (matchesPreloadSource && sharedPreloadOpenRequest > 0L) {
                            val openStatus = nativePausedOpenStatus(sharedPreloadOpenRequest)
                            sharedPreloadOpened = openStatus == 1
                            if (sharedPreloadOpened) sharedPreloadRetry.succeeded()
                            if (openStatus < 0) {
                                syncPath(403, 6)
                                cancelSharedLabAudio()
                                preloadStatus = "Local media open failed; retrying"
                                sharedPreloadOpenRequest = 0L
                                sharedMediaId = null
                                sharedPreloadRetry.failed(now)
                            }
                        } else {
                            sharedPreloadOpened = false
                        }
                        val identity = sharedPreloadIdentity?.takeIf { matchesPreloadSource && sharedPreloadOpened }
                        val preloadMediaId = state.mediaId ?: continue
                        val heartbeat = runCatching { withContext(Dispatchers.IO) { client.preload(preloadMediaId, state.preloadEpoch, identity) } }
                        if (!isActive || sharedClient !== client) break
                        if (heartbeat.isFailure) {
                            syncPath(403, 7)
                            val error = heartbeat.exceptionOrNull()
                            val status = (error as? SharedServerClient.HttpError)?.status ?: 0
                            android.util.Log.w("SharedAudioDiag",
                                "preload heartbeat failed http=$status kind=${error?.javaClass?.simpleName}")
                            cancelSharedLabAudio()
                            if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                            sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                            preloadStatus = "Preload readiness unavailable; playback held"
                            delay(1000)
                            continue
                        }
                        if (identity != null) preloadStatus = if (state.preloadReady) "Verified and opened; participants ready" else "Verified and opened; waiting for participants"
                    }
                    if (state.barrierError != lastBarrierError) {
                        SharedReadinessPolicy.errorMessage(state.barrierError)?.let {
                            Toast.makeText(this@VRActivity, it, Toast.LENGTH_LONG).show()
                        }
                        lastBarrierError = state.barrierError
                    }
                    // Register a joined follower before a first media selection too.
                    // The server still decides which registered clients a barrier requires.
                    if (state.barrier == null && (!sharedPreloadMode || (sharedMediaId == state.mediaId && sharedSourcePath != null))) {
                        val readiness = runCatching { withContext(Dispatchers.IO) { client.readiness() } }
                        if (readiness.isFailure && state.questAudioPhase == "await_attach") {
                            val nowMs = android.os.SystemClock.elapsedRealtime()
                            if (lastAttachReadinessFailureLogMs == 0L || nowMs - lastAttachReadinessFailureLogMs >= 1000L) {
                                val error = readiness.exceptionOrNull()
                                val status = (error as? SharedServerClient.HttpError)?.status ?: 0
                                android.util.Log.w("SharedAudioDiag",
                                    "await_attach readiness heartbeat failed http=$status kind=${error?.javaClass?.simpleName}")
                                lastAttachReadinessFailureLogMs = nowMs
                            }
                        }
                    }
                    val liveId = state.questAudio?.takeIf { state.questAudioMode == "live_pcm_51_v1" }
                    val liveTicket = state.liveStartTicket
                    val liveTicketMatches = liveId != null && liveTicket != null &&
                        liveTicket.routeEpoch == liveId.epoch && liveTicket.routeSession == liveId.session
                    if (liveTicketMatches && liveTicket!!.phase in setOf("released", "consumed") &&
                        scheduledTicketGeneration == null &&
                        scheduledTicketCompletedGeneration != liveTicket.generation) {
                        android.util.Log.e("SharedAudioDiag", "released live-start ticket has no local frame schedule")
                        if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                        stopLiveQuest(client, liveId!!)
                        cancelSharedLabAudio()
                        continue
                    }
                    if (scheduledTicketGeneration != null &&
                        (!liveTicketMatches || liveTicket!!.generation != scheduledTicketGeneration ||
                            liveTicket.phase in setOf("revoking", "revoked", "quarantined"))) {
                        if (scheduledStartRequest > 0L) nativePausePreloaded(scheduledStartRequest)
                        scheduledTicketGeneration = null
                        scheduledStartRequest = 0L
                        scheduledStartWindow = null
                        scheduledStartNativeArmed = false
                        scheduledStartReadySent = false
                    }
                    if (liveId != null && state.questAudioPhase == "await_attach" &&
                        state.questAudioLeader && liveTicket == null && liveQuestArmed) {
                        // Reserve before the elected headset opens its TQA2 sender.
                        // Other viewers will observe the same ticket in /session.
                        val reserved = runCatching { withContext(Dispatchers.IO) {
                            client.reserveScheduledLiveStart(liveId)
                        } }
                        if (reserved.isFailure) {
                            val error = reserved.exceptionOrNull()
                            val status = (error as? SharedServerClient.HttpError)?.status ?: 0
                            val reason = (error as? SharedServerClient.HttpError)?.safeReason ?: "unknown"
                            android.util.Log.w("SharedAudioDiag",
                                "scheduled live-start reservation pending http=$status reason=$reason kind=${error?.javaClass?.simpleName}")
                            delay(250)
                            // Fall through to renew /armed below. Continuing here starves
                            // the leader heartbeat while a reservation is temporarily rejected.
                        } else {
                            continue
                        }
                    }
                    if (liveTicketMatches && liveTicket!!.phase == "scheduled" &&
                        scheduledTicketGeneration != liveTicket.generation &&
                        scheduledTicketCompletedGeneration != liveTicket.generation) {
                        if (scheduledStartRequest > 0L) nativePausePreloaded(scheduledStartRequest)
                        val path = sharedSourcePath
                        val request = sharedPreloadOpenRequest
                        val policy = scheduledLiveStartClockPolicy()
                        val window = policy?.let {
                            sharedClockSampler.planLiveStart(client, liveTicket, it)
                        }
                        if (policy != null && window == null) {
                            // Clock exchanges refresh asynchronously. A missing or stale
                            // roster is not a permanent route failure; keep the server's
                            // arming deadline authoritative and retry after another poll.
                            delay(250)
                            continue
                        }
                        val landed = if (path != null && liveQuestLanding > 0L)
                            nativeBarrierLanding(path, liveQuestLanding) else null
                        val readyForSchedule = policy != null && window != null && path != null &&
                            state.questAudioParticipant && state.preloadReady && sharedPreloadMode &&
                            sharedPreloadOpened && request > 0L && nativePausedOpenStatus(request) == 1 &&
                            sharedMediaId == state.mediaId && sharedOpenedGeneration == state.mediaGeneration &&
                            sharedSourceMatches() && state.questAudio == liveId &&
                            SharedFollowerPolicy.matchesSilentLanding(state.position, landed) &&
                            liveTicket.deadlineMonotonicNs != null && liveTicket.armingDeadlineMonotonicNs != null
                        if (!readyForSchedule) {
                            android.util.Log.e("SharedAudioDiag", "scheduled live-start prerequisites unavailable")
                            if (request > 0L) nativePausePreloaded(request)
                            stopLiveQuest(client, liveId)
                            cancelSharedLabAudio()
                            continue
                        }
                        val targetPosition = state.position
                        val nativeResult = nativeSchedulePreloadedPlayback(
                            request, window!!.preferredLocalNs, targetPosition)
                        if (nativeResult == -3) {
                            delay(25)
                            continue
                        }
                        if (nativeResult !in 1..3) {
                            android.util.Log.e("SharedAudioDiag", "native scheduled frame release rejected status=$nativeResult")
                            nativePausePreloaded(request)
                            stopLiveQuest(client, liveId)
                            cancelSharedLabAudio()
                            continue
                        }
                        scheduledTicketGeneration = liveTicket.generation
                        scheduledStartRequest = request
                        scheduledStartWindow = window
                        scheduledStartNativeArmed = true
                    }
                    if (liveTicketMatches && liveTicket!!.phase == "scheduled" &&
                        scheduledTicketGeneration == liveTicket.generation &&
                        scheduledStartNativeArmed && !scheduledStartReadySent) {
                        val window = scheduledStartWindow
                        if (window == null) {
                            stopLiveQuest(client, liveId!!)
                            cancelSharedLabAudio()
                            continue
                        }
                        val ready = runCatching { withContext(Dispatchers.IO) {
                            client.readyScheduledLiveStart(liveId!!, liveTicket, window)
                        } }
                        if (ready.isSuccess) {
                            scheduledStartReadySent = true
                        } else {
                            val status = (ready.exceptionOrNull() as? SharedServerClient.HttpError)?.status
                            if (status == 409 || status == 400) {
                                nativePausePreloaded(scheduledStartRequest)
                                scheduledTicketGeneration = null
                                scheduledStartRequest = 0L
                                scheduledStartWindow = null
                                scheduledStartNativeArmed = false
                                scheduledStartReadySent = false
                            } else {
                                delay(100)
                                continue
                            }
                        }
                    }
                    if (scheduledTicketGeneration != null && state.playing &&
                        scheduledStartRequest > 0L) {
                        // Authorize the native timer before the live-route branch
                        // stops diagnostic sampling and skips ordinary sync apply.
                        nativeAuthorizePreloaded(scheduledStartRequest)
                    }
                    if (liveId != null && LiveRoutePolicy.stopClockSampler(state.questAudioPhase) &&
                        sharedClockSamplerBinding == clockSamplerBinding) {
                        // The live route's next commit starts permitting PCM. Stop
                        // and join diagnostics first, then re-read the session so
                        // no pre-stop snapshot can authorize a stale release.
                        val samplerStopped = sharedClockSampler.stopAndJoin(clockSamplerBinding)
                        if (sharedClockSamplerBinding == clockSamplerBinding) sharedClockSamplerBinding = null
                        if (!samplerStopped || !isActive || sharedClient !== client ||
                            !barrierGate.current(barrierSession)) break
                        continue
                    }
                    if (LiveRoutePolicy.shouldStartClockSampler(
                            state.questAudioPhase, sharedClockSamplerBinding != null)) {
                        val restarted = sharedClockSampler.start(client)
                        clockSamplerBinding = restarted
                        sharedClockSamplerBinding = restarted
                        android.util.Log.i("SharedAudioDiag",
                            "clock sampler restarted phase=${state.questAudioPhase ?: "idle"}")
                    }
                    if (liveId != null && state.questAudioPhase == "await_attach") {
                        val path = sharedSourcePath
                        val preloadModeReady = sharedPreloadMode
                        val preloadFileReady = sharedPreloadOpened
                        val sourceMatches = sharedSourceMatches()
                        val paused = !state.playing
                        val pathPresent = path != null
                        val landingPresent = liveQuestLanding > 0L
                        val mediaMatches = state.mediaId == sharedMediaId
                        if (!preloadModeReady || !preloadFileReady || !sourceMatches || !paused ||
                            !pathPresent || !landingPresent || !mediaMatches) {
                            android.util.Log.w("SharedAudioDiag",
                                "pre-attach prerequisites failed mode=$preloadModeReady opened=$preloadFileReady " +
                                    "source_match=$sourceMatches paused=$paused path_present=$pathPresent " +
                                    "landing_present=$landingPresent media_match=$mediaMatches")
                            syncPath(403, 8)
                            stopLiveQuest(client, liveId, "attach_precondition")
                            cancelSharedLabAudio(); continue
                        }
                        val needsInitialArm = !liveQuestArmed
                        if (needsInitialArm) {
                            val armStatus = nativeArmLiveRouteMute(
                                path!!, liveQuestLanding, liveId.epoch, liveId.session, liveId.session)
                            if (armStatus != 1) {
                                val armCategory = when (armStatus) {
                                    0 -> "bridge_input_or_controller_lock"
                                    2 -> "session_missing"
                                    3 -> "source_mismatch"
                                    4 -> "playback_not_paused"
                                    5 -> "barrier_landing_missing"
                                    6 -> "sync_target_lock_failed"
                                    7 -> "sync_target_missing"
                                    8 -> "sync_target_epoch_mismatch"
                                    9 -> "sync_target_request_mismatch"
                                    20 -> "route_mute_lock_failed"
                                    21 -> "route_mute_lease_invalid"
                                    22 -> "route_mute_output_unavailable"
                                    23 -> "route_mute_output_not_eligible"
                                    24 -> "route_mute_lease_busy_or_epoch_stale"
                                    25 -> "route_mute_binding_empty"
                                    26 -> "route_mute_revision_exhausted"
                                    else -> "unknown"
                                }
                                android.util.Log.w("SharedAudioDiag",
                                    "pre-attach native mute arm failed status=$armStatus category=$armCategory")
                                syncPath(403, 9)
                                stopLiveQuest(client, liveId, "native_arm_failed")
                                cancelSharedLabAudio(); continue
                            }
                            liveQuestId = liveId; liveQuestMedia = state.mediaId; liveQuestPreload = state.preloadEpoch
                            liveQuestArmed = true
                        }
                        val nativeArmedStatus = nativeLiveRouteMuteArmed(
                            liveId.epoch, liveId.session, liveId.session)
                        if (nativeArmedStatus != 1) {
                            syncPath(403, 10)
                            syncPath(403, 15)
                            android.util.Log.w("SharedAudioDiag",
                                "pre-attach native armed snapshot failed status=$nativeArmedStatus")
                            stopLiveQuest(client, liveId); cancelSharedLabAudio(); continue
                        }
                        val armedResult = acknowledgeLiveQuestArmed(client, liveId, state)
                        if (armedResult.isFailure) {
                            val error = armedResult.exceptionOrNull()
                            val status = (error as? SharedServerClient.HttpError)?.status ?: 0
                            syncPath(403, 10)
                            syncPath(403, 16)
                            syncPath(405, status)
                            android.util.Log.w("SharedAudioDiag",
                                "pre-attach armed acknowledgement failed http=$status kind=${error?.javaClass?.simpleName}")
                            stopLiveQuest(client, liveId, "armed_ack_failed")
                            cancelSharedLabAudio(); continue
                        }
                        if (needsInitialArm) {
                            android.util.Log.i("SharedAudioDiag", "pre-attach armed acknowledgement accepted")
                        }

                        val liveTicket = state.liveStartTicket
                        val nativeMuteCallbackConfirmed =
                            nativeLiveRouteMuteConfirmed(liveId.epoch, liveId.session, liveId.session) == 1
                        if (liveTicket?.phase == "preparing" &&
                            LiveRoutePolicy.mayAcknowledgeMuted(
                                liveTicket.phase, state.playing, nativeArmedStatus == 1,
                                nativeMuteCallbackConfirmed) &&
                            liveQuestMutedTicketGeneration != liveTicket.generation) {
                            val muted = runCatching { withContext(Dispatchers.IO) {
                                client.mutedLiveQuestAudio(liveId, liveTicket.generation)
                            } }
                            if (muted.isSuccess) {
                                liveQuestMutedTicketGeneration = liveTicket.generation
                                android.util.Log.i("SharedAudioDiag",
                                    "pre-attach muted acknowledgement accepted " +
                                        "callback_confirmed=$nativeMuteCallbackConfirmed " +
                                        "paused_gate_armed=${!state.playing && nativeArmedStatus == 1}")
                            } else {
                                val status = (muted.exceptionOrNull() as? SharedServerClient.HttpError)?.status ?: 0
                                val current = if (status == 409) runCatching {
                                    withContext(Dispatchers.IO) { client.session() }
                                }.getOrNull() else null
                                val currentTicket = current?.liveStartTicket
                                val reconciled = current?.questAudio == liveId &&
                                    current.questAudioMode == "live_pcm_51_v1" &&
                                    currentTicket != null && currentTicket.generation == liveTicket.generation &&
                                    currentTicket.phase in setOf("scheduled", "released", "consumed")
                                if (reconciled) {
                                    liveQuestMutedTicketGeneration = liveTicket.generation
                                    android.util.Log.i("SharedAudioDiag",
                                        "pre-attach muted acknowledgement confirmed by scheduled ticket")
                                } else {
                                    syncPath(403, 19)
                                    syncPath(405, status)
                                    android.util.Log.w("SharedAudioDiag",
                                        "pre-attach muted acknowledgement failed http=$status kind=${muted.exceptionOrNull()?.javaClass?.simpleName}")
                                    stopLiveQuest(client, liveId, "muted_ack_failed")
                                    cancelSharedLabAudio(); continue
                                }
                            }
                        }
                    }
                    if (liveId == null || state.questAudioPhase != "playing") {
                        consecutivePlayingAckFailures = 0
                        firstPlayingAckFailureAtMs = 0L
                    }
                    if (liveId != null && state.questAudioPhase == "playing") {
                        val localLiveFailure = when {
                            !liveQuestArmed -> 1
                            liveQuestId != liveId -> 2
                            !state.playing -> 3
                            state.barrier != null -> 4
                            nativeLiveRouteMuteArmed(liveId.epoch, liveId.session, liveId.session) != 1 -> 5
                            else -> 0
                        }
                        val armedResult = if (localLiveFailure == 0)
                            acknowledgeLiveQuestArmed(client, liveId, state) else null
                        if (localLiveFailure != 0) {
                            syncPath(403, 11)
                            syncPath(404, localLiveFailure)
                            stopLiveQuest(client, liveId); cancelSharedLabAudio(); continue
                        }
                        if (armedResult?.isFailure == true) {
                            val err = armedResult.exceptionOrNull()
                            val nowFailureMs = android.os.SystemClock.elapsedRealtime()
                            if (consecutivePlayingAckFailures == 0) firstPlayingAckFailureAtMs = nowFailureMs
                            val nextFailures = consecutivePlayingAckFailures + 1
                            val elapsedMs = nowFailureMs - firstPlayingAckFailureAtMs
                            if (LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
                                    isIoTransportError = err is java.io.IOException,
                                    isHttpError = err is SharedServerClient.HttpError,
                                    consecutiveFailuresAfterThis = nextFailures,
                                    elapsedSinceFirstFailureMs = elapsedMs)) {
                                consecutivePlayingAckFailures = nextFailures
                                android.util.Log.w("SharedAudioDiag",
                                    "playing armed_ack transient failure #$nextFailures kind=${err?.javaClass?.simpleName}; keeping mute latched and retrying")
                                delay(250)
                                continue
                            }
                            syncPath(403, 11)
                            syncPath(404, (err as? SharedServerClient.HttpError)?.status ?: -1)
                            stopLiveQuest(client, liveId); cancelSharedLabAudio(); continue
                        }
                        if (LiveRoutePolicy.mayAcknowledgeMuted(state.liveStartTicket?.phase, state.playing, liveQuestArmed,
                                nativeLiveRouteMuteConfirmed(liveId.epoch, liveId.session, liveId.session) == 1)) {
                            val mutedResult = runCatching { withContext(Dispatchers.IO) {
                                client.mutedLiveQuestAudio(liveId, state.liveStartTicket?.generation)
                            } }
                            if (mutedResult.isFailure) {
                                val err = mutedResult.exceptionOrNull()
                                val nowFailureMs = android.os.SystemClock.elapsedRealtime()
                                if (consecutivePlayingAckFailures == 0) firstPlayingAckFailureAtMs = nowFailureMs
                                val nextFailures = consecutivePlayingAckFailures + 1
                                val elapsedMs = nowFailureMs - firstPlayingAckFailureAtMs
                                if (LiveRoutePolicy.shouldTolerateTransientPlayingAckFailure(
                                        isIoTransportError = err is java.io.IOException,
                                        isHttpError = err is SharedServerClient.HttpError,
                                        consecutiveFailuresAfterThis = nextFailures,
                                        elapsedSinceFirstFailureMs = elapsedMs)) {
                                    consecutivePlayingAckFailures = nextFailures
                                    android.util.Log.w("SharedAudioDiag",
                                        "playing muted_ack transient failure #$nextFailures kind=${err?.javaClass?.simpleName}; keeping mute latched and retrying")
                                    delay(250)
                                    continue
                                }
                                syncPath(403, 12)
                                stopLiveQuest(client, liveId); cancelSharedLabAudio(); continue
                            }
                            consecutivePlayingAckFailures = 0
                            firstPlayingAckFailureAtMs = 0L
                            if (LiveRoutePolicy.mayCommit(
                                    state.questAudioLeader, true, liveQuestCommitted,
                                    clockSamplerStopped = sharedClockSamplerBinding == null)) {
                                val commit = runCatching { withContext(Dispatchers.IO) {
                                    client.commitLiveQuestAudio(liveId, state.liveStartTicket?.generation)
                                } }
                                if (commit.isSuccess) liveQuestCommitted = true
                                else if ((commit.exceptionOrNull() as? SharedServerClient.HttpError)?.status != 409) {
                                    syncPath(403, 13)
                                    stopLiveQuest(client, liveId); cancelSharedLabAudio(); continue
                                }
                            }
                        } else {
                            consecutivePlayingAckFailures = 0
                            firstPlayingAckFailureAtMs = 0L
                        }
                    }
                    if (silentQuestOpening && state.questAudioPhase == "await_attach") {
                        val lease = silentQuestLease
                        val path = sharedSourcePath
                        val ticket = state.liveStartTicket
                        val exactLiveLease = liveId != null && lease?.id == liveId
                        val nativeMuteArmed = liveId != null &&
                            nativeLiveRouteMuteArmed(liveId.epoch, liveId.session, liveId.session) == 1
                        val mayPreAttachLiveSender = liveId != null && LiveRoutePolicy.mayPreAttachLiveSender(
                            ticketPhase = ticket?.phase,
                            ticketMatchesRoute = liveTicketMatches && exactLiveLease,
                            leader = state.questAudioLeader,
                            paused = !state.playing,
                            nativeMuteArmed = nativeMuteArmed,
                            locallyMutedGeneration = liveQuestMutedTicketGeneration,
                            ticketGeneration = ticket?.generation,
                            alreadyAttached = liveQuestSenderAttached,
                        ) && path != null && sharedSourceMatches() && silentQuestLandingRequest > 0L
                        if (mayPreAttachLiveSender) {
                            // The exact preparing receiver needs encoded packets
                            // to prime its closed PCM queue before ticket release.
                            // The native route mute gate is already armed, so
                            // this does not open local headset output.
                            val attachResult = nativeAttachLabAudio(path!!, silentQuestLandingRequest)
                            android.util.Log.i("SharedAudioDiag",
                                "live prestart sender attach result=$attachResult generation=${ticket?.generation ?: 0L}")
                            if (attachResult != 1) {
                                stopLiveQuest(client, liveId!!, "prestart_sender_attach")
                                cancelSharedLabAudio()
                                continue
                            }
                            liveQuestSenderAttached = true
                        }
                        if (liveId != null && ticket == null) {
                            delay(100)
                            continue
                        }
                        if (liveId != null && ticket?.phase !in setOf("released", "consumed")) {
                            delay(100)
                            continue
                        }
                        val eligible = lease != null && state.questAudio == lease.id && !state.playing && path != null &&
                            sharedSourceMatches() && silentQuestLandingRequest > 0L
                        if (eligible) {
                            val attachResult = if (liveId != null &&
                                (!state.questAudioLeader || liveQuestSenderAttached)) 1
                                else nativeAttachLabAudio(path!!, silentQuestLandingRequest)
                            android.util.Log.i("SharedAudioDiag", "native attach result=$attachResult")
                            if (attachResult != 1) {
                                cancelSharedLabAudio()
                                continue
                            }
                            if (liveId != null && state.questAudioLeader) liveQuestSenderAttached = true
                            val attachTicket = silentQuestAttachFence.begin(lease!!)
                            val started = runCatching { withContext(Dispatchers.IO) {
                                client.attachSilentQuestAudio(lease.id, state.liveStartTicket?.generation)
                            } }
                            val attachStatus = (started.exceptionOrNull() as? SharedServerClient.HttpError)?.status ?: 0
                            android.util.Log.i("SharedAudioDiag", "server attach success=${started.isSuccess} http=$attachStatus")
                            if (started.isSuccess) {
                                val accepted = silentQuestAttachFence.complete(attachTicket) {
                                    if (silentQuestLease === lease) {
                                        silentQuestOpening = false
                                        silentQuestStarted = true
                                    }
                                }
                                if (!accepted || silentQuestLease !== lease) {
                                    // Cancellation may have raced the HTTP request. Revoke after
                                    // the late success so it cannot leave the server playing.
                                    withContext(kotlinx.coroutines.NonCancellable + Dispatchers.IO) {
                                        runCatching { client.cancelSilentQuestAudio(lease.id) }
                                    }
                                }
                            }
                            else if (liveId == null || (started.exceptionOrNull() as? SharedServerClient.HttpError)?.status != 409) cancelSharedLabAudio()
                            // This snapshot is still paused; applying it after the
                            // server release would invalidate the new mute lease.
                            continue
                        } else {
                            android.util.Log.w("SharedAudioDiag", "attach precondition failed: lease=${lease != null} matches=${lease != null && state.questAudio == lease.id} paused=${!state.playing} path=${path != null} landing=${silentQuestLandingRequest > 0L}")
                            cancelSharedLabAudio()
                        }
                    }
                    // Never apply the paused snapshot again after arming: native
                    // pause invalidates the gate. Followers wait for the leader.
                    if (liveId != null && state.questAudioPhase == "await_attach") {
                        delay(250)
                        continue
                    }
                    // This app-private marker is created by the explicit debug settings action.
                    // Exported intents cannot opt in or request server audio output.
                    val liveMarker = File(filesDir, LiveAudioDebugFiles.START_FILE)
                    val liveOptedIn = liveQuestOptedIn()
                    val preloadSourceMatches = sharedSourceMatches()
                    val markerMediaMatches = sharedMediaId == state.mediaId
                    val pendingSyncAuto = pendingSyncTestAutoStartMediaId
                    if (pendingSyncAuto != null && state.mediaId == pendingSyncAuto &&
                        sharedPreloadMode && silentQuestLease == null && !state.playing &&
                        state.questAudio == null && state.questAudioPhase == null &&
                        !state.audioEnabled && state.preloadReady && sharedPreloadOpened &&
                        preloadSourceMatches && markerMediaMatches && state.selectedAudioStream != null) {
                        pendingSyncTestAutoStartMediaId = null
                        val markerQueued =
                            if (liveOptedIn && !liveMarker.isFile) {
                                requestLiveAudioForNextSharedSession()
                            } else {
                                liveMarker.isFile
                            }
                        android.util.Log.i(
                            "SharedAudioDiag",
                            "pendingSyncAuto firing media=${pendingSyncAuto.take(12)} live_optin=$liveOptedIn marker_queued=$markerQueued",
                        )
                        requestUiPanelHidden()
                        nativeRequestControlsPanelVisible()
                    }
                    // Re-evaluate marker AFTER pendingSyncAuto may have just created liveMarker
                    // so Sound Sync Test launches Denon 5.1 immediately on the same poll tick.
                    val marker = if (liveOptedIn && liveMarker.isFile) liveMarker else File(filesDir, "quest_audio_shared_silent.optin")
                    val requestLive = marker == liveMarker
                    val claimed = File(filesDir, "quest_audio_shared_silent.claimed")
                    val markerAvailable = marker.isFile
                    val startEligible = BuildConfig.DEBUG && sharedPreloadMode && silentQuestLease == null && !state.playing &&
                        !state.audioEnabled && state.preloadReady && sharedPreloadOpened && preloadSourceMatches && markerMediaMatches
                    val markerDiagnostic = "debug=${BuildConfig.DEBUG} live_optin=$liveOptedIn live_marker=${liveMarker.isFile} " +
                        "marker_available=$markerAvailable live_output=$requestLive eligible=$startEligible " +
                        "lease_absent=${silentQuestLease == null} paused=${!state.playing} pc_audio_off=${!state.audioEnabled} " +
                        "preload_ready=${state.preloadReady} preload_opened=$sharedPreloadOpened source_match=$preloadSourceMatches media_match=$markerMediaMatches"
                    if (markerDiagnostic != lastLiveStartMarkerDiagnostic) {
                        android.util.Log.i("SharedAudioDiag", "start marker state $markerDiagnostic")
                        lastLiveStartMarkerDiagnostic = markerDiagnostic
                    }
                    val markerClaimed = startEligible && markerAvailable && marker.renameTo(claimed)
                    if (startEligible && markerAvailable && !markerClaimed) {
                        android.util.Log.w("SharedAudioDiag", "start marker claim failed live_output=$requestLive")
                    }
                    if (markerClaimed) {
                        android.util.Log.i("SharedAudioDiag", "start marker claimed live_output=$requestLive")
                        val consent = runCatching { claimed.length() <= 512 &&
                            org.json.JSONObject(claimed.readText()).let {
                                it.opt("allow_plaintext_lan") == true &&
                                    (if (requestLive) it.opt("allow_live_output") == true else it.opt("silent_sink_only") == true)
                            } }.getOrDefault(false)
                        claimed.delete()
                        syncPath(301, if (consent) 1 else 0)
                        android.util.Log.i("SharedAudioDiag", "start marker consent valid=$consent live_output=$requestLive")
                        if (consent) {
                            // Do not lose an issued lease when the polling job is cancelled
                            // while the HTTP response is in flight; it must be revoked below.
                            val requestedAt = android.os.SystemClock.elapsedRealtime()
                            val leaseResult = runCatching { withContext(kotlinx.coroutines.NonCancellable + Dispatchers.IO) { client.requestSilentQuestAudio(state, requestLive) } }
                            val leaseError = leaseResult.exceptionOrNull()
                            val leaseStatus = (leaseError as? SharedServerClient.HttpError)?.status ?: 0
                            syncPath(302, if (leaseResult.isSuccess) 1 else
                                ((leaseError as? SharedServerClient.HttpError)?.status ?: -1))
                            android.util.Log.i("SharedAudioDiag", "lease result success=${leaseResult.isSuccess} http=$leaseStatus kind=${leaseError?.javaClass?.simpleName}")
                            val lease = leaseResult.getOrNull()
                            if (lease != null) {
                                if (!isActive || sharedClient !== client || sharedPreloadEpoch != lease.preloadEpoch ||
                                    sharedMediaId != lease.mediaId || android.os.SystemClock.elapsedRealtime() >= requestedAt + 4000L) {
                                    withContext(kotlinx.coroutines.NonCancellable + Dispatchers.IO) { runCatching { client.cancelSilentQuestAudio(lease.id) } }
                                    continue
                                }
                                silentQuestLease = lease
                                silentQuestAttachFence.begin(lease)
                                silentQuestOpenDeadline = requestedAt + (if (requestLive) 30000L else 8500L)
                                val path = sharedPreloadResult?.absolutePath
                                val address = runCatching { withContext(Dispatchers.IO) { client.questAudioAddress(lease) } }.getOrNull()
                                val configureEligible = isActive && sharedClient === client && silentQuestLease === lease &&
                                    path != null && path == sharedSourcePath && sharedPreloadEpoch == lease.preloadEpoch &&
                                    sharedMediaId == lease.mediaId && address != null
                                val configureStatus = if (configureEligible) nativeConfigurePostSeekLabAudio(path!!, address!!, lease.token,
                                        lease.id.epoch, lease.id.session, lease.source,
                                        if (requestLive) lease.mediaId else "",
                                        if (requestLive) lease.mediaGeneration else 0L,
                                        if (requestLive) lease.selectedAudioStream ?: -1 else -1) else 0
                                android.util.Log.i("SharedAudioDiag", "sender configure eligible=$configureEligible path_present=${path != null} path_match=${path != null && path == sharedSourcePath} address_present=${address != null} native_status=$configureStatus")
                                if (configureEligible && configureStatus == 1) {
                                    sharedLabAudioArmed = true
                                    silentQuestOpening = true
                                    val bootstrap = runCatching { withContext(Dispatchers.IO) { client.bootstrapSilentQuestAudio(lease.id) } }
                                    syncPath(303, if (bootstrap.isSuccess) 1 else
                                        ((bootstrap.exceptionOrNull() as? SharedServerClient.HttpError)?.status ?: -1))
                                    val bootstrapStatus = (bootstrap.exceptionOrNull() as? SharedServerClient.HttpError)?.status ?: 0
                                    android.util.Log.i("SharedAudioDiag", "bootstrap success=${bootstrap.isSuccess} http=$bootstrapStatus")
                                    if (bootstrap.isFailure) cancelSharedLabAudio()
                                } else if (silentQuestLease === lease) cancelSharedLabAudio()
                            }
                        }
                    }
                    if (sharedPreloadId != null && sharedPreloadId != state.mediaId) { cancelSharedPreload(); sharedPreloadId = null; sharedPreloadRetry.reset() }
                    val decision = SharedFollowerPolicy.decide(
                        sharedMediaId.takeIf { sharedOpenedGeneration == state.mediaGeneration &&
                            (!sharedPreloadMode || sharedOpenedAudioStream == state.selectedAudioStream) &&
                            state.silentPcmProbe == (silentPreloadRequest > 0L && silentPreloadRequest == sharedPreloadOpenRequest) },
                        state.mediaId, sharedSourcePath != null)
                    syncPath(106, when (decision) {
                        SharedFollowerPolicy.Action.WAIT -> 0
                        SharedFollowerPolicy.Action.PAUSE -> 1
                        SharedFollowerPolicy.Action.OPEN -> 2
                        SharedFollowerPolicy.Action.APPLY -> 3
                    })
                    if (decision == SharedFollowerPolicy.Action.PAUSE || decision == SharedFollowerPolicy.Action.WAIT) {
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        sharedMediaId = null
                        delay(1000)
                        continue
                    }
                    val mediaId = state.mediaId
                    if (mediaId == null) { syncPath(107); continue }
                    if (mediaId == pendingStopMediaId && (!state.playing || now >= pendingStopUntilMs)) {
                        pendingStopMediaId = null
                        pendingStopUntilMs = 0L
                    }
                    val suppressRecentStopOpen = mediaId == pendingStopMediaId && now < pendingStopUntilMs
                    // Respect explicit close/dismiss of the current video without disconnecting from the server,
                    // but never block Pause/Apply for an already-opened video or block Auto Calibrate.
                    if ((mediaId == dismissedSharedMediaId || suppressRecentStopOpen) &&
                        decision == SharedFollowerPolicy.Action.OPEN &&
                        autoCalib?.active != true &&
                        !SyncTestAsset.isChirpClip(state.mediaName) &&
                        pendingUserSelectMediaId != mediaId &&
                        pendingSyncTestAutoStartMediaId != mediaId &&
                        !syncTestOverlayActive &&
                        (!state.playing || suppressRecentStopOpen)) {
                        delay(500)
                        continue
                    }
                    if (state.playing && !suppressRecentStopOpen && dismissedSharedMediaId != null) {
                        dismissedSharedMediaId = null
                    }
                    if (decision == SharedFollowerPolicy.Action.OPEN) {
                        if (sharedPreloadMode && sharedSourcePath != null &&
                            sharedOpenedGeneration == state.mediaGeneration &&
                            sharedOpenedAudioStream != state.selectedAudioStream && sharedPreloadOpenRequest > 0L) {
                            nativePausePreloaded(sharedPreloadOpenRequest)
                            sharedPreloadOpenRequest = 0L
                            sharedPreloadOpened = false
                        }
                        // Do not send a session update here: followers only consume authority.
                        if (sharedPreloadMode && !sharedPreloadRetry.mayRetry(now)) { delay(1000); continue }
                        if (sharedPreloadMode && sharedPreloadId != mediaId) {
                            sharedPreloadJob?.cancel()
                            sharedPreloadResult = null
                            sharedPreloadIdentity = null
                            sharedPreloadOpened = false
                            sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                            sharedPreloadId = mediaId
                            preloadStatus = "Checking identity"
                            android.util.Log.i("SharedAudioDiag", "preload start media=${mediaId.take(12)}")
                            sharedPreloadJob = syncScope.launch {
                            val job = kotlin.coroutines.coroutineContext[Job]!!
                                val result = runCatching { withContext(Dispatchers.IO) {
                                    val identity = client.identity(mediaId)
                                    android.util.Log.i("SharedAudioDiag", "preload identity ok media=${mediaId.take(12)} name=${identity.name} size=${identity.size}")
                                    val importDir =
                                        if (identity.name.equals(SyncTestAsset.FILE_NAME, ignoreCase = true)) {
                                            runCatching { SyncTestAsset.ensureExtracted(this@VRActivity).parentFile }.getOrNull()
                                        } else if (identity.name.equals(SyncTestAsset.CHIRP_FILE_NAME, ignoreCase = true)) {
                                            runCatching { SyncTestAsset.ensureChirpExtracted(this@VRActivity).parentFile }.getOrNull()
                                        } else {
                                            File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_MOVIES), "3DSync_Test")
                                        }
                                    val file = preloadCache.download(client, identity, { job.isActive }, { n, total ->
                                        if (job.isActive) preloadStatus = "Downloading $n / $total bytes"
                                    }, importDir)
                                    identity to file
                                } }
                                if (job.isActive && sharedPreloadId == mediaId) {
                                    result.onSuccess { (identity, file) ->
                                        sharedPreloadIdentity = identity
                                        sharedPreloadResult = file
                                        preloadStatus = "Verified"
                                        android.util.Log.i("SharedAudioDiag", "preload verified media=${mediaId.take(12)} file=${file.name}")
                                    }
                                        .onFailure { error ->
                                            sharedPreloadId = null
                                            android.util.Log.w("SharedAudioDiag", "preload fail media=${mediaId.take(12)} kind=${error.javaClass.simpleName} msg=${error.message}")
                                            if (error is CorruptPreloadEntryException) {
                                                sharedPreloadRetry.cancel()
                                                preloadStatus = error.message ?: "Cached media is corrupt; exit the app, reopen and delete it."
                                            } else {
                                                sharedPreloadRetry.failed(android.os.SystemClock.elapsedRealtime())
                                                preloadStatus = "Download failed; retrying"
                                            }
                                        }
                                }
                            }
                        }
                        val local = if (sharedPreloadMode) sharedPreloadResult else null
                        if (sharedPreloadMode && local == null) { delay(1000); continue }
                        val replacement = try { if (local == null) SharedMediaProxy(client, mediaId) else null } catch (_: Exception) {
                            syncPath(108)
                            sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                            delay(1000)
                            continue
                        }
                        sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                        if (sharedStreamingOpenRequest > 0L) {
                            nativePausePreloaded(sharedStreamingOpenRequest)
                            sharedStreamingOpenRequest = 0L
                        }
                        if (sharedProxy != null) nativeStopVideo()
                        sharedProxy?.close()
                        sharedProxy = replacement
                        sharedMediaId = mediaId
                        sharedOpenedGeneration = state.mediaGeneration
                        sharedOpenedAudioStream = state.selectedAudioStream
                        val path = local?.absolutePath ?: replacement!!.url
                        sharedSourcePath = path
                        val source = if (local != null) PlaybackSource.LocalFile(path, local.length()) else PlaybackSource.Http(path)
                        updateCurrentPlaybackSource(source, if (sharedPreloadMode) (state.selectedAudioTrackOrdinal ?: 0) else 0)
                        if (sharedPreloadMode) nativeSetAudioTrack(state.selectedAudioTrackOrdinal ?: 0)
                        startSession(source)
                        val name = state.mediaName ?: "Shared video"
                        controlsPresentation?.updateTitle(name)
                        applyFormat3dOverride(source)
                        val detected = nativeDetectFilenameScreenMode(name)
                        if (detected >= 0 && format3dStore.get(source.historyKey()) == null) nativeSetScreenModeOverride(detected)
                        if (state.audioEnabled) nativeSetVolume(0f)
                        if (sharedPreloadMode) {
                            // Private debug-only command, exact cached path and explicit LAN consent.
                            if (!state.silentPcmProbe) {
                                consumingSharedLabAudio = true
                                try { consumeLabAudio(path) } finally { consumingSharedLabAudio = false }
                            } else cancelSharedLabAudio()
                            sharedLabAudioArmed = !state.silentPcmProbe && labAudioConfigured
                            sharedPreloadOpenRequest = nativePlayVideoPausedMode(path, state.silentPcmProbe)
                            silentPreloadRequest = if (state.silentPcmProbe) sharedPreloadOpenRequest else 0L
                            if (sharedPreloadOpenRequest <= 0L && sharedLabAudioArmed) {
                                nativeCancelLabAudio()
                                sharedLabAudioArmed = false
                            }
                        } else if (state.playing) {
                            sharedStreamingOpenRequest = 0L
                            nativePlayVideo(path, state.position.toFloat().coerceAtLeast(0f))
                        } else {
                            // Avoid flashing playback & hiding the menu when opening a paused HTTP stream.
                            sharedStreamingOpenRequest = nativePlayVideoPausedMode(path, false)
                            if (sharedStreamingOpenRequest <= 0L) {
                                sharedMediaId = null
                                preloadStatus = "Stream open failed; retrying"
                            }
                        }
                        if (sharedPreloadMode && sharedPreloadOpenRequest <= 0L) {
                            sharedMediaId = null
                            sharedPreloadRetry.failed(now)
                            preloadStatus = "Local media open failed; retrying"
                        }
                        if (state.playing || syncTestOverlayActive || pendingSyncTestAutoStartMediaId != null || pendingUserSelectMediaId == mediaId) {
                            if (pendingUserSelectMediaId == mediaId) pendingUserSelectMediaId = null
                            requestUiPanelHidden()
                        } else {
                            // Keep the user in the menu on passive background preload open.
                            nativeRequestUiPanelVisible()
                        }
                        lastSeek = 0L
                    }
                    val path = sharedSourcePath
                    if (path == null) { syncPath(109); continue }
                    if (state.silentStartPreparing && state.liveStartTicket == null) {
                        if (sharedPreloadOpenRequest > 0) nativePausePreloaded(sharedPreloadOpenRequest)
                        delay(100)
                        continue
                    }
                    if (state.scheduledStartIn != null && state.liveStartTicket == null) {
                        val request = sharedPreloadOpenRequest
                        val window = SharedServerClient.localStartWindow(state, start / 1000.0, received / 1000.0)
                        if (request > 0) nativePausePreloaded(request)
                        val landed = silentLanding?.takeIf { it.first == request }
                            ?.let { nativeBarrierLanding(path, it.second) }
                        if (window != null && state.silentPcmProbe && !state.playing && state.preloadReady &&
                            sharedPreloadOpened && request > 0 && request == silentPreloadRequest &&
                            SharedFollowerPolicy.matchesSilentLanding(state.position, landed) &&
                            sharedOpenedGeneration == state.mediaGeneration && sharedMediaId == state.mediaId &&
                            sharedSourceMatches() && nativePausedOpenStatus(request) == 1) {
                            runCatching { withContext(Dispatchers.IO) {
                                if (android.os.SystemClock.elapsedRealtime() / 1000.0 < window.earliestSeconds) {
                                    client.acknowledgeSilentStart(state)
                                }
                            } }
                        }
                        delay(100)
                        continue
                    }
                    val barrier = state.barrier
                    val liveBootstrapLanding = state.questAudioMode == "live_pcm_51_v1" &&
                        state.questAudioPhase == "landing"
                    if (liveBootstrapLanding && barrier == null) {
                        liveAudioLandingDiagnostics.missingBarrier(state.questAudioPhase!!, state.revision)
                    }
                    if (barrier != null) {
                        silentLanding = null
                        if (sharedPreloadMode && !sharedPreloadOpened) {
                            if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                            val heartbeat = runCatching { withContext(Dispatchers.IO) { client.readiness() } }
                            if (liveBootstrapLanding) {
                                val error = heartbeat.exceptionOrNull()
                                liveAudioLandingDiagnostics.response(
                                    "readiness_preload_wait", heartbeat.isSuccess,
                                    (error as? SharedServerClient.HttpError)?.status,
                                    error?.javaClass?.simpleName,
                                )
                            }
                            delay(250)
                            continue
                        }
                        val submit = barrierGate.submit(barrierSession, barrier) { id ->
                            nativeBarrierSeek(path, barrier.target, id)
                        }
                        if (submit == BarrierOwnerGate.Result.STALE) {
                            if (liveBootstrapLanding) {
                                liveAudioLandingDiagnostics.barrier(
                                    state.questAudioPhase!!, state.revision, barrier.epoch, barrier.target,
                                    submit.name, false, null,
                                )
                            }
                            break
                        }
                        if (submit == BarrierOwnerGate.Result.TERMINAL) {
                            if (liveBootstrapLanding) {
                                liveAudioLandingDiagnostics.barrier(
                                    state.questAudioPhase!!, state.revision, barrier.epoch, barrier.target,
                                    submit.name, false, null,
                                )
                            }
                            if (reportedLocalBarrierFailure != barrier) {
                                reportedLocalBarrierFailure = barrier
                                android.util.Log.e("VRActivity", "Barrier submission rejected or IDs exhausted; restart process if exhausted")
                            }
                            val heartbeat = runCatching { withContext(Dispatchers.IO) { client.readiness() } }
                            if (liveBootstrapLanding) {
                                val error = heartbeat.exceptionOrNull()
                                liveAudioLandingDiagnostics.response(
                                    "readiness_heartbeat", heartbeat.isSuccess,
                                    (error as? SharedServerClient.HttpError)?.status,
                                    error?.javaClass?.simpleName,
                                )
                            }
                            delay(250)
                            continue
                        }
                        val barrierRequest = barrierGate.requestId(barrierSession, barrier)
                        val landed = if (barrierRequest != null) nativeBarrierLanding(path, barrierRequest) else -1.0
                        val landingStatus = if (liveBootstrapLanding && barrierRequest != null)
                            nativeBarrierLandingStatus(path, barrierRequest) else null
                        if (liveBootstrapLanding) {
                            liveAudioLandingDiagnostics.barrier(
                                state.questAudioPhase!!, state.revision, barrier.epoch, barrier.target,
                                submit.name, barrierRequest != null, landed, landingStatus,
                            )
                        }
                        if (landed >= barrier.target && landed <= barrier.target + 2.0) {
                            if (silentQuestLease != null && state.questAudioPhase == "landing") silentQuestLandingRequest = barrierRequest!!
                            if (state.questAudioMode == "live_pcm_51_v1" && state.questAudioPhase == "landing") liveQuestLanding = barrierRequest!!
                            val acknowledged = runCatching { withContext(Dispatchers.IO) { client.readiness(barrier, landed) } }
                            if (liveBootstrapLanding) {
                                val error = acknowledged.exceptionOrNull()
                                liveAudioLandingDiagnostics.response(
                                    "readiness_landing", acknowledged.isSuccess,
                                    (error as? SharedServerClient.HttpError)?.status,
                                    error?.javaClass?.simpleName,
                                )
                            }
                            if (state.silentPcmProbe && acknowledged.isSuccess && barrierRequest != null) {
                                silentLanding = sharedPreloadOpenRequest to barrierRequest
                            }
                        } else {
                            val heartbeat = runCatching { withContext(Dispatchers.IO) { client.readiness() } }
                            if (liveBootstrapLanding) {
                                val error = heartbeat.exceptionOrNull()
                                liveAudioLandingDiagnostics.response(
                                    "readiness_heartbeat", heartbeat.isSuccess,
                                    (error as? SharedServerClient.HttpError)?.status,
                                    error?.javaClass?.simpleName,
                                )
                            }
                        }
                        delay(250)
                        continue
                    }
                    silentLanding = null
                    val projected = if (state.silentPcmProbe) {
                        SharedServerClient.projectCommittedPosition(state, start / 1000.0, received / 1000.0,
                            android.os.SystemClock.elapsedRealtime() / 1000.0) ?: state.position
                    } else state.position + if (state.playing) (now - start) / 2000.0 else 0.0
                    // A correction seek destroys the sender's generation. Keep
                    // this debug capture generation stable; explicit session
                    // seek still revokes the lease through the server.
                    val streamingUserJump = !sharedPreloadMode && (
                        (state.revision != lastStreamingServerRev &&
                            lastStreamingServerPos.isFinite() &&
                            kotlin.math.abs(state.position - lastStreamingServerPos) > 0.4) ||
                            kotlin.math.abs(projected - (lastStreamingServerPos.takeIf { it.isFinite() } ?: projected)) > 2.0
                        )
                    lastStreamingServerRev = state.revision
                    lastStreamingServerPos = state.position
                    val seekCooldownMs = if (!sharedPreloadMode && streamingUserJump) 400L else if (!sharedPreloadMode) 1500L else 5000L
                    val allowSeek = liveQuestId == null && silentQuestLease == null && (lastSeek == 0L || now - lastSeek >= seekCooldownMs)
                    val mediaReady = !sharedPreloadMode || (state.preloadRequired && sharedPreloadOpened)
                    val canPlay = state.playing && (!state.audioEnabled || state.referenceClockValid) &&
                        mediaReady && (!sharedPreloadMode || state.preloadReady)
                    if (scheduledTicketGeneration != null) {
                        if (!state.playing) {
                            val phase = state.liveStartTicket?.phase
                            if (phase == "released" || phase == "consumed") {
                                android.util.Log.e("SharedAudioDiag", "server released scheduled start while shared playback stayed paused")
                                nativePausePreloaded(scheduledStartRequest)
                                stopLiveQuest(client, liveId)
                                cancelSharedLabAudio()
                            }
                            delay(25)
                            continue
                        }
                        nativeAuthorizePreloaded(scheduledStartRequest)
                        when (nativePreloadedPlaybackStartStatus(scheduledStartRequest)) {
                            3 -> {
                                scheduledTicketCompletedGeneration = scheduledTicketGeneration
                                scheduledTicketGeneration = null
                                scheduledStartRequest = 0L
                                scheduledStartWindow = null
                                scheduledStartNativeArmed = false
                                scheduledStartReadySent = false
                            }
                            -3, 1, 2 -> {
                                delay(25)
                                continue
                            }
                            else -> {
                                android.util.Log.e("SharedAudioDiag", "native scheduled frame release failed")
                                nativePausePreloaded(scheduledStartRequest)
                                if (liveId != null) stopLiveQuest(client, liveId)
                                cancelSharedLabAudio()
                                delay(25)
                                continue
                            }
                        }
                    }
                    val activeOpenRequest = if (sharedPreloadMode) sharedPreloadOpenRequest else sharedStreamingOpenRequest
                    if (activeOpenRequest > 0L) {
                        if (canPlay) nativeAuthorizePreloaded(activeOpenRequest) else nativePausePreloaded(activeOpenRequest)
                    }
                    val explicitSeek = mediaReady && liveQuestId == null && silentQuestLease == null &&
                        state.pausedSeekRevision?.let { it != submittedPausedSeek } == true
                    val result = nativeSyncApplyState(path, projected, canPlay,
                        SharedFollowerPolicy.mayCorrect(allowSeek, state.playing, canPlay, mediaReady), explicitSeek)
                    if (explicitSeek && result == 2) submittedPausedSeek = state.pausedSeekRevision
                    syncPath(110, result)
                    if (result == 2) lastSeek = now
                } else if (liveQuestId != null || now - lastSuccess > 3000L) {
                    fastRouteHandshake = false
                    syncPath(403, 14)
                    cancelSharedLabAudio()
                    syncPath(112)
                    val activePauseRequest = if (sharedPreloadMode) sharedPreloadOpenRequest else sharedStreamingOpenRequest
                    if (activePauseRequest > 0L) nativePausePreloaded(activePauseRequest)
                    sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
                } else {
                    syncPath(111)
                }
                delay(
                    when {
                        fastRouteHandshake -> 100L
                        fastPollAutoCalib -> 250L
                        !sharedPreloadMode && sharedPlaying -> 250L
                        !sharedPreloadMode -> 500L
                        else -> 1000L
                    },
                )
            }
        }.also { job -> job.invokeOnCompletion {
            sharedClockSampler.stop(clockSamplerBinding)
            if (sharedClockSamplerBinding == clockSamplerBinding) sharedClockSamplerBinding = null
            barrierGate.closeSession(barrierSession)
        } }
    }

    fun requestPlaybackToggle() {
        val client = sharedClient
        if (client == null || sharedSourcePath == null || !sharedSourceMatches()) {
            nativeTogglePlayPause()
            return
        }
        val desired = !sharedPlaying
        syncScope.launch {
            val result = runCatching { withContext(Dispatchers.IO) {
                val state = client.session()
                require(state.mediaId == sharedMediaId)
                // Route normal Play through the live Quest -> Denon 5.1 path whenever eligible,
                // and NEVER fall through to silent client.update(playing=true) if a live route
                // or sync-test auto-start is already in flight (that revokes the Denon route!).
                val liveStartInFlight =
                    sharedPreloadMode &&
                        (silentQuestLease != null ||
                            pendingSyncTestAutoStartMediaId != null ||
                            state.questAudioPhase != null ||
                            File(filesDir, LiveAudioDebugFiles.START_FILE).isFile)
                if (desired && liveStartInFlight && !state.audioEnabled) {
                    return@withContext state
                }
                val startLiveDenon =
                    desired &&
                        sharedPreloadMode &&
                        liveQuestOptedIn() &&
                        hasLiveAudioStartClockPolicy() &&
                        !state.audioEnabled &&
                        silentQuestLease == null &&
                        state.preloadReady &&
                        sharedPreloadOpened &&
                        state.selectedAudioStream != null
                if (startLiveDenon) {
                    val queued = requestLiveAudioForNextSharedSession()
                    if (queued) {
                        dismissedSharedMediaId = null
                        return@withContext state
                    }
                }
                client.update(
                    playing = desired,
                    expectedRevision = state.revision,
                    readinessRequired = if (sharedPreloadMode && desired) true else SharedReadinessPolicy.requiredForPlay(state.audioEnabled, desired),
                    preloadRequired = if (!sharedPreloadMode && desired) false else null,
                )
            } }
            result.onSuccess { state ->
                SharedReadinessPolicy.errorMessage(state.barrierError)?.let {
                    Toast.makeText(this@VRActivity, it, Toast.LENGTH_LONG).show()
                }
            }
            result.onFailure { Toast.makeText(this@VRActivity, "Shared control failed", Toast.LENGTH_SHORT).show() }
        }
    }

    fun requestPlaybackSeek(position: Float) {
        val client = sharedClient
        if (client == null) {
            nativeSeekVideo(position)
            return
        }
        if (sharedSourcePath == null || !sharedSourceMatches()) return
        val mediaAtGesture = sharedMediaId ?: return
        val generationAtGesture = sharedOpenedGeneration
        val commandId = java.util.UUID.randomUUID().toString()
        syncScope.launch {
            val result = runCatching {
                val state = withContext(Dispatchers.IO) { client.session() }
                require(sharedClient === client && sharedSourceMatches() && sharedMediaId == mediaAtGesture &&
                    sharedOpenedGeneration == generationAtGesture)
                val preloaded = sharedPreloadMode
                withContext(Dispatchers.IO) {
                    client.seekOpenedMedia(state, mediaAtGesture, generationAtGesture,
                        position.toDouble().coerceAtLeast(0.0), commandId, preloaded)
                }
            }
            result.onSuccess { state ->
                SharedReadinessPolicy.errorMessage(state.barrierError)?.let {
                    Toast.makeText(this@VRActivity, it, Toast.LENGTH_LONG).show()
                }
            }
            result.onFailure { Toast.makeText(this@VRActivity, "Shared seek failed", Toast.LENGTH_SHORT).show() }
        }
    }

    external fun nativeDetectFilenameScreenMode(name: String): Int
    private external fun nativeEncodedAudioExportStatus(): Int
    private external fun nativeRouteMuteCallbackStatus(epoch: Long, session: String, source: String): Int
    private external fun nativeConfigureLabAudio(path: String, address: String, token: String, epoch: Long, session: String, source: String,
                                                 mediaId: String, mediaGeneration: Long, streamIndex: Int): Int
    private external fun nativeConfigurePostSeekLabAudio(path: String, address: String, token: String, epoch: Long, session: String, source: String,
                                                         mediaId: String, mediaGeneration: Long, streamIndex: Int): Int
    private external fun nativeCancelLabAudio()
    private external fun nativeReleaseRouteMuteAfterRemoteStop(epoch: Long, session: String, source: String): Int
    private external fun nativeAttachLabAudio(path: String, request: Long): Int
    private external fun nativeArmLiveRouteMute(path: String, request: Long, epoch: Long, session: String, source: String): Int
    private external fun nativeLiveRouteMuteArmed(epoch: Long, session: String, source: String): Int
    private external fun nativeLiveRouteMuteConfirmed(epoch: Long, session: String, source: String): Int
    private var labAudioConfigured = false
    private var sharedLabAudioArmed = false
    private var consumingSharedLabAudio = false
    private var labStatusGeneration = 0L

    // ADB run-as writes this app-private file. An exported intent alone cannot arm it.
    // The file is consumed on the next local file load, even on parse/match failure.
    private fun consumeLabAudio(path: String) {
        labAudioConfigured = false
        if (!BuildConfig.DEBUG) return
        val generation = ++labStatusGeneration
        File(filesDir, "quest_audio_lab.status").delete()
        val command = File(filesDir, "quest_audio_lab.json")
        val claimed = File(filesDir, "quest_audio_lab.claimed")
        if (!command.renameTo(claimed)) return
        android.util.Log.i("TucaAudioLab", "command_claimed")
        try {
            if (claimed.length() !in 1L..8192L) {
                android.util.Log.w("TucaAudioLab", "command_size_rejected")
                return
            }
            val json = org.json.JSONObject(claimed.readText())
            val expected = json.getString("path")
            val address = json.getString("address")
            val token = json.getString("token")
            val epoch = json.getLong("epoch")
            val session = json.getString("session")
            val source = json.getString("source")
            if (expected != path || !json.optBoolean("allow_plaintext_lan", false) ||
                (consumingSharedLabAudio && json.opt("silent_sink_only") != true)) {
                android.util.Log.w("TucaAudioLab", "command_path_or_consent_rejected")
                return
            }
            if (nativeConfigureLabAudio(path, address, token, epoch, session, source, "", 0L, -1) != 1) {
                android.util.Log.w("TucaAudioLab", "native_configuration_rejected")
                return
            }
            labAudioConfigured = true
            android.util.Log.i("TucaAudioLab", "native_configured")
            val handler = android.os.Handler(android.os.Looper.getMainLooper())
            val deadline = android.os.SystemClock.elapsedRealtime() + 30000
            val status = File(filesDir, "quest_audio_lab.status")
            val poll = object : Runnable {
                private var sequence = 0L
                override fun run() {
                    if (generation != labStatusGeneration) return
                    val value = org.json.JSONObject().put("epoch", epoch).put("session", session)
                        .put("source", source).put("muted", nativeRouteMuteCallbackStatus(epoch, session, source) == 1)
                        .put("sender", nativeEncodedAudioExportStatus()).put("sequence", ++sequence)
                    val published = runCatching {
                        val temp = File(filesDir, "quest_audio_lab.status.tmp")
                        temp.writeText(value.toString())
                        temp.renameTo(status)
                    }.getOrDefault(false)
                    if (!published) android.util.Log.w("TucaAudioLab", "status_publish_failed")
                    if (android.os.SystemClock.elapsedRealtime() < deadline) handler.postDelayed(this, 200)
                }
            }
            handler.post(poll)
        } catch (_: Exception) {
            // Never log a credential or path.
            android.util.Log.w("TucaAudioLab", "command_parse_or_configuration_error")
        } finally {
            claimed.delete()
        }
    }

    // Diagnostic snapshot only. Not an authenticated ACK or proof of physical
    // silence; the caller must not use it to activate an audio route.
    internal fun debugRouteMuteCallbackStatus(epoch: Long, session: String, source: String): Boolean =
        isDebuggable && nativeRouteMuteCallbackStatus(epoch, session, source) == 1

    // No configuration is exposed until route ownership and local mute are
    // enforced for the complete session. A RESET ACK is not output readiness.
    internal fun debugEncodedAudioExportStatus(): Int =
        if (isDebuggable) nativeEncodedAudioExportStatus() else 0
    private val syncScope = CoroutineScope(Dispatchers.Main)
    private val syncClient = SyncClient(syncScope) { target, allowSeek ->
        val source = currentPlaybackSource as? PlaybackSource.Http
        if (source?.url != target.mediaUrl) {
            -1
        } else {
            nativeSyncApplyState(target.mediaUrl, target.position, target.playing, allowSeek)
        }
    }
    private var syncBase: String? = null
    private var syncResumed = false
    private var autoPlayGeneration = 0
    private var pendingSyncAutoPlay: String? = null
    private var pendingSyncMute = false
    private val syncAutoPlayHandler = android.os.Handler(android.os.Looper.getMainLooper())
    private val syncAutoPlayRunnable = Runnable {
        val url = pendingSyncAutoPlay
        if (syncResumed && url != null) {
            pendingSyncAutoPlay = null
            if (pendingSyncMute) nativeSetVolume(0f)
            playUrl(url)
        }
    }

    private fun scheduleSyncAutoPlay() {
        syncAutoPlayHandler.removeCallbacks(syncAutoPlayRunnable)
        if (syncResumed && pendingSyncAutoPlay != null) {
            syncAutoPlayHandler.postDelayed(syncAutoPlayRunnable, AUTO_PLAY_DELAY_MS)
        }
    }

    private fun configureSync(intent: Intent?) {
        // The exported launcher activity accepts extras from other apps. Never enable this
        // unauthenticated control surface in production builds.
        if (!isDebuggable || intent == null || !intent.hasExtra("sync_url")) return
        syncClient.stop()
        autoPlayGeneration++
        syncAutoPlayHandler.removeCallbacks(syncAutoPlayRunnable)
        pendingSyncAutoPlay = null
        pendingSyncMute = false
        syncBase = SyncProtocol.baseUrl(intent.getStringExtra("sync_url") ?: "")
        if (syncBase == null) {
            android.util.Log.w("TucaSync", "Sync disabled (empty or invalid sync_url)")
        } else {
            android.util.Log.w("TucaSync", "Experimental sync enabled: HTTP is unauthenticated; trusted LAN only")
            pendingSyncAutoPlay = SyncProtocol.autoPlayUrl(
                isDebuggable,
                intent.getBooleanExtra("sync_autoplay", false),
                syncBase,
                intent.hasExtra(EXTRA_AUTO_PLAY_PATH),
            )
            pendingSyncMute = pendingSyncAutoPlay != null && intent.getBooleanExtra("sync_mute", false)
            if (pendingSyncAutoPlay != null) pendingAutoPlayPath = null
            if (intent.getBooleanExtra("sync_autoplay", false) && pendingSyncAutoPlay == null) {
                android.util.Log.w("TucaSync", "Sync autoplay rejected; do not combine with video_path")
            }
            if (syncResumed) syncClient.start(syncBase!!)
            scheduleSyncAutoPlay()
        }
    }

    private fun nativeSyncApplyState(path: String, position: Double, playing: Boolean, allowSeek: Boolean,
                                     explicitSeek: Boolean = false): Int =
        nativeSyncApplyStateMode(path, position, playing, if (explicitSeek) 2 else if (allowSeek) 1 else 0)

    private external fun nativeSyncApplyStateMode(path: String, position: Double, playing: Boolean, seekMode: Int): Int
    private external fun nativePlayVideoPausedMode(path: String, silent: Boolean): Long
    private external fun nativePausedOpenStatus(requestId: Long): Int
    private external fun nativePausePreloaded(requestId: Long)
    private external fun nativeAuthorizePreloaded(requestId: Long)
    private external fun nativeSchedulePreloadedPlayback(requestId: Long, deadlineMonotonicNs: Long, targetPositionSec: Double): Int
    private external fun nativePreloadedPlaybackStartStatus(requestId: Long): Int
    private external fun nativeBarrierSeek(path: String, position: Double, id: Long): Int
    private external fun nativeBarrierLanding(path: String, id: Long): Double
    private external fun nativeBarrierLandingStatus(path: String, id: Long): Int
    private external fun nativeStartSyncDiagnostics(path: String): Int
    private external fun nativeSyncDiagnostic(code: Int, value: Int)
    external fun nativeSyncCalibrationStep(direction: Int): Int
    external fun nativeSyncCalibrationSet(offsetMs: Int): Int
    external fun nativeSetSyncCalibrationMode(enabled: Boolean)
    external fun nativeSetLocalMuteDuringAvr(enabled: Boolean)
    external fun nativeSetAutoCalibMode(mode: Int)

    private val syncCalibPrefs by lazy {
        getSharedPreferences("shared_server_sync_calibration", Context.MODE_PRIVATE)
    }
    private val sharedServerUiPrefs by lazy {
        getSharedPreferences("shared_server_ui", Context.MODE_PRIVATE)
    }
    @Volatile private var lastReconciledDelayTs: Long = -1L
    private val defaultAudioDelayMs = -30
    @Volatile var syncCalibrationListener: ((Int) -> Unit)? = null
    @Volatile private var syncTestOverlayActive: Boolean = false
    @Volatile private var syncTestDismissedForPlay: Boolean = false
    @Volatile private var dismissedSharedMediaId: String? = null
    @Volatile private var pendingStopMediaId: String? = null
    @Volatile private var pendingStopUntilMs: Long = 0L
    @Volatile private var pendingSyncTestAutoStartMediaId: String? = null
    @Volatile private var pendingUserSelectMediaId: String? = null
    @Volatile private var localSyncTestActive: Boolean = false
    @Volatile private var syncTestLaunchInProgress: Boolean = false
    @Volatile private var syncTestRestoreStreaming: Boolean = false

    fun isSyncTestOverlayActive(): Boolean = syncTestOverlayActive

    fun setSyncTestOverlayActive(active: Boolean, statusText: String? = null) {
        syncTestOverlayActive = active
        nativeSetSyncCalibrationMode(active)
        val initialDelay = nativeSyncCalibrationStep(0)
        if (active) {
            syncTestDismissedForPlay = false
            syncCalibrationListener = { ms ->
                saveAndSyncAudioDelay(ms) { savedMs, _, _ ->
                    val sign = if (savedMs >= 0) "+" else ""
                    controlsPresentation?.updateSyncTestDelay(savedMs, "Saved: $sign$savedMs ms (this headset)")
                }
            }
            controlsPresentation?.setSyncTestOverlayVisible(true, initialDelay)
            if (statusText != null) {
                controlsPresentation?.updateSyncTestDelay(initialDelay, statusText)
            }
            requestUiPanelHidden()
            nativeRequestControlsPanelVisible()
        } else {
            pendingSyncTestAutoStartMediaId = null
            syncCalibrationListener = null
            controlsPresentation?.setSyncTestOverlayVisible(false, initialDelay)
        }
    }

    fun requestSyncTestAutoStart(mediaId: String) {
        pendingSyncTestAutoStartMediaId = mediaId
        pendingUserSelectMediaId = mediaId
        setSyncTestOverlayActive(true, "Starting Sound Sync Test…")
    }

    /** One-button sequential automatic delay calibration using orthogonal 1-6 / 6-1 kHz chirps. */
    fun startAutoDelayCalibration() {
        val granted =
            androidx.core.content.ContextCompat.checkSelfPermission(
                this,
                android.Manifest.permission.RECORD_AUDIO,
            ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        if (!granted) {
            pendingAutoCalibAfterPermission = true
            runOnUiThread {
                controlsPresentation?.updateSyncTestDelay(
                    nativeSyncCalibrationStep(0),
                    "Allow microphone permission to run auto calibration…",
                )
            }
            androidx.core.app.ActivityCompat.requestPermissions(
                this,
                arrayOf(android.Manifest.permission.RECORD_AUDIO),
                REQ_AUTO_CALIB_MIC,
            )
            return
        }
        val client = sharedClient
        if (client == null || !liveQuestOptedIn()) {
            controlsPresentation?.updateSyncTestDelay(
                nativeSyncCalibrationStep(0),
                "Connect to the 3D Syncplayer server first",
            )
            return
        }
        // Do NOT switch sharedPreloadMode to true before selectMedia(chirpClip.id, true)
        // succeeds on the server; otherwise sharedPoll can call client.identity() on the
        // currently streaming 50+ GB movie and stall both headsets hashing it over SMB.
        val wasStreaming = !sharedPreloadMode
        autoCalibCompletedRunId = null
        autoCalibActiveRunTurn = null
        syncScope.launch(Dispatchers.IO) {
            runCatching { SyncTestAsset.ensureChirpExtracted(this@VRActivity) }
            val chirpClip =
                runCatching {
                    val entries = client.library(null)
                    val all = mutableListOf<SharedServerClient.Entry>()
                    entries.forEach { e ->
                        if (e.directory) runCatching { all.addAll(client.library(e.id)) } else all.add(e)
                    }
                    all.firstOrNull { !it.directory && it.name.equals(SyncTestAsset.CHIRP_FILE_NAME, ignoreCase = true) }
                }.getOrNull()
            if (chirpClip == null) {
                withContext(Dispatchers.Main) {
                    controlsPresentation?.updateSyncTestDelay(
                        nativeSyncCalibrationStep(0),
                        "AutoCalib_Chirp.51.mp4 not found on server",
                    )
                }
                return@launch
            }
            val currentSessionRes = runCatching { client.session() }
            val currentSession = currentSessionRes.getOrElse { err ->
                android.util.Log.w("SharedAudioDiag", "auto_calib session fetch failed: ${err.message}", err)
                withContext(Dispatchers.Main) {
                    controlsPresentation?.updateSyncTestDelay(
                        nativeSyncCalibrationStep(0),
                        "Auto calibrate error: ${err.message ?: err.javaClass.simpleName}",
                    )
                }
                return@launch
            }
            lastAutoCalibReturnMediaId = currentSession.mediaId?.takeIf { !SyncTestAsset.isChirpClip(currentSession.mediaName) }
            lastAutoCalibReturnPreload = currentSession.preloadRequired
            val startedRes = runCatching {
                client.startAutoCalibration(lastAutoCalibReturnMediaId, lastAutoCalibReturnPreload)
            }
            val started = startedRes.getOrElse { err ->
                android.util.Log.w("SharedAudioDiag", "auto_calib start failed: ${err.message}", err)
                withContext(Dispatchers.Main) {
                    controlsPresentation?.updateSyncTestDelay(
                        nativeSyncCalibrationStep(0),
                        "Auto calibrate start failed: ${err.message ?: err.javaClass.simpleName}",
                    )
                }
                return@launch
            }
            val fresh = runCatching { client.session() }.getOrNull() ?: currentSession
            dismissedSharedMediaId = null
            syncTestDismissedForPlay = false
            pendingUserSelectMediaId = chirpClip.id
            val needsSelect = fresh.mediaId != chirpClip.id || !fresh.preloadRequired || !fresh.preloadReady || fresh.selectedAudioStream == null
            if (needsSelect) {
                var sel = runCatching { client.selectMedia(chirpClip.id, true, fresh) }
                if (sel.exceptionOrNull() is SharedServerClient.HttpError &&
                    (sel.exceptionOrNull() as SharedServerClient.HttpError).status == 409) {
                    val retrySession = runCatching { client.session() }.getOrNull()
                    if (retrySession != null) {
                        sel = runCatching { client.selectMedia(chirpClip.id, true, retrySession) }
                    }
                }
                if (sel.isFailure) {
                    pendingUserSelectMediaId = null
                    val err = sel.exceptionOrNull()
                    android.util.Log.w("SharedAudioDiag", "auto_calib select chirp failed: ${err?.message}", err)
                    withContext(Dispatchers.Main) {
                        controlsPresentation?.updateSyncTestDelay(
                            nativeSyncCalibrationStep(0),
                            "Could not load chirp clip: ${err?.message ?: "unknown"}",
                        )
                    }
                    return@launch
                }
                withContext(Dispatchers.Main) {
                    applyCalibrationPreloadTransition(client, chirpClip.id, wasStreaming)
                }
            } else {
                withContext(Dispatchers.Main) {
                    applyCalibrationPreloadTransition(client, chirpClip.id, wasStreaming)
                }
            }
            withContext(Dispatchers.Main) {
                controlsPresentation?.updateSyncTestDelay(
                    nativeSyncCalibrationStep(0),
                    "Auto Calibrating 1/${started.total} — preparing chirps…",
                )
            }
        }
    }

    private fun boostVolumeForAutoCalib() {
        runCatching {
            val am = getSystemService(android.content.Context.AUDIO_SERVICE) as android.media.AudioManager
            val maxVol = am.getStreamMaxVolume(android.media.AudioManager.STREAM_MUSIC)
            if (autoCalibSavedStreamVolume == null) {
                autoCalibSavedStreamVolume = am.getStreamVolume(android.media.AudioManager.STREAM_MUSIC)
            }
            val targetVol = kotlin.math.round(maxVol * 0.70f).toInt().coerceIn(1, maxVol)
            am.setStreamVolume(android.media.AudioManager.STREAM_MUSIC, targetVol, 0)
            nativeSetVolume(1.0f)
            android.util.Log.i("SharedAudioDiag", "auto_calib volume boosted stream=$targetVol/$maxVol (saved=$autoCalibSavedStreamVolume)")
        }
    }

    private fun restoreVolumeAfterAutoCalib() {
        val saved = autoCalibSavedStreamVolume ?: return
        autoCalibSavedStreamVolume = null
        runCatching {
            val am = getSystemService(android.content.Context.AUDIO_SERVICE) as android.media.AudioManager
            val maxVol = am.getStreamMaxVolume(android.media.AudioManager.STREAM_MUSIC)
            am.setStreamVolume(android.media.AudioManager.STREAM_MUSIC, saved.coerceIn(0, maxVol), 0)
            android.util.Log.i("SharedAudioDiag", "auto_calib volume restored stream=$saved/$maxVol")
        }
    }

    private fun runActiveAutoCalibrationCapture(
        client: SharedServerClient,
        autoCalib: SharedServerClient.AutoCalibrationState,
    ) {
        autoCalibRecordJob?.cancel()
        boostVolumeForAutoCalib()
        val startDelayMs = nativeSyncCalibrationStep(0)
        runOnUiThread {
            controlsPresentation?.updateSyncTestDelay(
                startDelayMs,
                "Auto Calibrating ${autoCalib.index + 1}/${autoCalib.total} — listening (stay quiet)…",
            )
        }
        autoCalibRecordJob =
            syncScope.launch(Dispatchers.IO) {
                val sr = AutoDelayCalibrator.SAMPLE_RATE_HZ
                val targetSamples = (sr * 2.55).toInt()
                val pcm = ShortArray(targetSamples)
                var readTotal = 0
                var sourceName = "none"
                val minBuf =
                    android.media.AudioRecord.getMinBufferSize(
                        sr,
                        android.media.AudioFormat.CHANNEL_IN_MONO,
                        android.media.AudioFormat.ENCODING_PCM_16BIT,
                    ).coerceAtLeast(sr / 2)
                var recorder: android.media.AudioRecord? = null
                try {
                    for (source in intArrayOf(
                        android.media.MediaRecorder.AudioSource.UNPROCESSED,
                        android.media.MediaRecorder.AudioSource.MIC,
                    )) {
                        val candidate =
                            runCatching {
                                android.media.AudioRecord(
                                    source,
                                    sr,
                                    android.media.AudioFormat.CHANNEL_IN_MONO,
                                    android.media.AudioFormat.ENCODING_PCM_16BIT,
                                    minBuf * 2,
                                )
                            }.getOrNull()
                        if (candidate != null && candidate.state == android.media.AudioRecord.STATE_INITIALIZED) {
                            recorder = candidate
                            sourceName =
                                if (source == android.media.MediaRecorder.AudioSource.UNPROCESSED) "UNPROCESSED" else "MIC"
                            break
                        }
                        candidate?.release()
                    }
                    val activeRec = recorder ?: run {
                        pendingSyncTestAutoStartMediaId = null
                        nativeSetAutoCalibMode(2)
                        runCatching {
                            client.reportAutoCalibration(
                                autoCalib.runId,
                                ok = false,
                                delayMs = null,
                                deltaMs = null,
                                pulses = 0,
                                spreadMs = null,
                                error = "Microphone unavailable",
                            )
                        }
                        return@launch
                    }
                    activeRec.startRecording()
                    while (isActive && readTotal < targetSamples) {
                        val n = activeRec.read(pcm, readTotal, (targetSamples - readTotal).coerceAtMost(2048))
                        if (n <= 0) break
                        readTotal += n
                    }
                    runCatching { activeRec.stop() }
                } catch (_: SecurityException) {
                    pendingSyncTestAutoStartMediaId = null
                    nativeSetAutoCalibMode(2)
                    runCatching {
                        client.reportAutoCalibration(
                            autoCalib.runId,
                            ok = false,
                            delayMs = null,
                            deltaMs = null,
                            pulses = 0,
                            spreadMs = null,
                            error = "Microphone permission denied",
                        )
                    }
                    return@launch
                } finally {
                    recorder?.release()
                    pendingSyncTestAutoStartMediaId = null
                    nativeSetAutoCalibMode(2)
                    restoreVolumeAfterAutoCalib()
                }
                if (!isActive) return@launch
                val res = AutoDelayCalibrator.analyzePcm16(pcm, readTotal, startDelayMs)
                android.util.Log.i(
                    "SharedAudioDiag",
                    "auto_calib src=$sourceName read=$readTotal ok=${res.ok} delta=${res.measuredDeltaMs} rec=${res.recommendedDelayMs} pairs=${res.matchedPairs} spread=${res.spreadMs} dSnr=${res.denonPeakSnr} qSnr=${res.questPeakSnr} ${res.debugInfo} err=${res.errorMessage}",
                )
                if (res.ok) {
                    nativeSyncCalibrationSet(res.recommendedDelayMs)
                    withContext(Dispatchers.Main) {
                        saveAndSyncAudioDelay(res.recommendedDelayMs) { savedMs, _, _ ->
                            controlsPresentation?.updateSyncTestDelay(
                                savedMs,
                                "Auto saved: $savedMs ms (${res.matchedPairs}/3, ±${"%.1f".format(res.spreadMs / 2.0)} ms)",
                            )
                        }
                    }
                } else {
                    withContext(Dispatchers.Main) {
                        controlsPresentation?.updateSyncTestDelay(
                            startDelayMs,
                            res.errorMessage ?: "Auto calibration failed",
                        )
                    }
                }
                runCatching {
                    client.reportAutoCalibration(
                        runId = autoCalib.runId,
                        ok = res.ok,
                        delayMs = if (res.ok) res.recommendedDelayMs else null,
                        deltaMs = res.measuredDeltaMs,
                        pulses = res.matchedPairs,
                        spreadMs = res.spreadMs,
                        error = res.errorMessage,
                    )
                }
            }
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQ_AUTO_CALIB_MIC && pendingAutoCalibAfterPermission) {
            pendingAutoCalibAfterPermission = false
            val granted = grantResults.isNotEmpty() && grantResults[0] == android.content.pm.PackageManager.PERMISSION_GRANTED
            if (granted) {
                startAutoDelayCalibration()
            } else {
                controlsPresentation?.updateSyncTestDelay(
                    nativeSyncCalibrationStep(0),
                    "Microphone permission needed for auto calibration",
                )
            }
        }
    }

    private fun applyCalibrationPreloadTransition(
        client: SharedServerClient,
        clipId: String,
        wasStreaming: Boolean,
    ) {
        if (wasStreaming || !sharedPreloadMode) {
            syncTestRestoreStreaming = true
        }
        pendingServerPreloadMode = true
        pendingServerPreloadModeUntilMs = android.os.SystemClock.elapsedRealtime() + 8_000L
        if (!sharedPreloadMode) {
            sharedPreloadMode = true
            cancelSharedPreload()
            sharedPreloadId = null
            sharedPreloadEpoch = 0L
            sharedPreloadRetry.reset()
            if (sharedStreamingOpenRequest > 0L) {
                nativePausePreloaded(sharedStreamingOpenRequest)
                sharedStreamingOpenRequest = 0L
            }
            sharedSourcePath?.let { nativeSyncApplyState(it, 0.0, false, false) }
            if (sharedProxy != null) nativeStopVideo()
            sharedProxy?.close()
            sharedProxy = null
            sharedSourcePath = null
            sharedMediaId = null
        }
        pendingSyncTestAutoStartMediaId = clipId
        resumeSharedAfterSelection(client)
    }

    /** Immediately launches the bundled Sound Sync Test full screen with the floating calibration bar. */
    fun launchSoundSyncTest() {
        if (syncTestLaunchInProgress) {
            setSyncTestOverlayActive(true, "Starting Sound Sync Test…")
            return
        }
        val wasStreaming = !sharedPreloadMode
        syncTestLaunchInProgress = true
        localSyncTestActive = false
        dismissedSharedMediaId = null
        syncTestDismissedForPlay = false
        setSyncTestOverlayActive(true, "Starting Sound Sync Test…")
        syncScope.launch(Dispatchers.IO) {
            try {
                val bundledFile = runCatching { SyncTestAsset.ensureExtracted(this@VRActivity) }.getOrNull()
                val client = sharedClient
                if (client != null && liveQuestOptedIn()) {
                    val clip =
                        runCatching {
                            val entries = client.library(null)
                            val all = mutableListOf<SharedServerClient.Entry>()
                            entries.forEach { e ->
                                if (e.directory) {
                                    runCatching { all.addAll(client.library(e.id)) }
                                } else {
                                    all.add(e)
                                }
                            }
                            all.firstOrNull { !it.directory && it.name.equals(SyncTestAsset.FILE_NAME, ignoreCase = true) }
                                ?: all.firstOrNull { !it.directory && it.name.equals("Audio_Video_Sync_Test.mp4", ignoreCase = true) }
                        }.getOrNull()
                    if (clip != null) {
                        val st = runCatching { client.session() }.getOrNull()
                        if (st != null) {
                            // Calibration ALWAYS runs via Preloaded Denon 5.1; DO NOT flip
                            // sharedPreloadMode until AFTER selectMedia(clip.id, true) succeeds,
                            // or sharedPoll can call client.identity() on a streaming 50+ GB movie.
                            pendingUserSelectMediaId = clip.id
                            val needsSelect = st.mediaId != clip.id || !st.preloadRequired || !st.preloadReady || st.selectedAudioStream == null
                            if (needsSelect) {
                                android.util.Log.i("SharedAudioDiag", "sync_test selectMedia clip=${clip.name} from=${st.mediaName} wasStreaming=$wasStreaming")
                                var sel = runCatching { client.selectMedia(clip.id, true, st) }
                                if (sel.exceptionOrNull() is SharedServerClient.HttpError &&
                                    (sel.exceptionOrNull() as SharedServerClient.HttpError).status == 409) {
                                    val retrySession = runCatching { client.session() }.getOrNull()
                                    if (retrySession != null) {
                                        sel = runCatching { client.selectMedia(clip.id, true, retrySession) }
                                    }
                                }
                                withContext(Dispatchers.Main) {
                                    if (sel.isSuccess) {
                                        applyCalibrationPreloadTransition(client, clip.id, wasStreaming)
                                        controlsPresentation?.updateSyncTestDelay(
                                            nativeSyncCalibrationStep(0),
                                            "Preparing Denon 5.1 sync test…",
                                        )
                                    } else {
                                        pendingUserSelectMediaId = null
                                        android.util.Log.w("SharedAudioDiag", "sync_test selectMedia failed: ${sel.exceptionOrNull()?.message}")
                                        if (bundledFile != null) {
                                            localSyncTestActive = true
                                            playFile(bundledFile.absolutePath)
                                            setSyncTestOverlayActive(true, "Local mode — Right Joystick ←/→ (±10 ms)")
                                        }
                                        Unit
                                    }
                                }
                            } else {
                                withContext(Dispatchers.Main) {
                                    applyCalibrationPreloadTransition(client, clip.id, wasStreaming)
                                    controlsPresentation?.updateSyncTestDelay(
                                        nativeSyncCalibrationStep(0),
                                        "Starting Denon 5.1 sync test…",
                                    )
                                }
                            }
                            return@launch
                        }
                    }
                }
                if (bundledFile != null) {
                    withContext(Dispatchers.Main) {
                        localSyncTestActive = true
                        playFile(bundledFile.absolutePath)
                        setSyncTestOverlayActive(true, "Right Joystick ←/→ (±10 ms)")
                    }
                } else {
                    withContext(Dispatchers.Main) {
                        controlsPresentation?.updateSyncTestDelay(
                            nativeSyncCalibrationStep(0),
                            "Sound test asset unavailable",
                        )
                    }
                }
            } finally {
                syncTestLaunchInProgress = false
            }
        }
    }

    fun exitSyncTestToMenu() {
        autoCalibRecordJob?.cancel()
        autoCalibRecordJob = null
        autoCalibActiveRunTurn = null
        restoreVolumeAfterAutoCalib()
        nativeSetAutoCalibMode(0)
        sharedClient?.let { c ->
            syncScope.launch(Dispatchers.IO) { runCatching { c.cancelAutoCalibration() } }
        }
        val wasLocal = localSyncTestActive
        syncTestRestoreStreaming = false
        localSyncTestActive = false
        syncTestDismissedForPlay = true
        dismissedSharedMediaId = sharedMediaId
        setSyncTestOverlayActive(false)
        if (wasLocal) {
            runCatching { nativeStopVideo() }
        } else {
            val client = sharedClient
            if (client != null) {
                syncScope.launch(Dispatchers.IO) {
                    runCatching {
                        val state = client.session()
                        if (state.playing || state.questAudioPhase != null) {
                            client.update(
                                playing = false,
                                expectedRevision = state.revision,
                                readinessRequired = false,
                            )
                        }
                    }
                }
            }
        }
        runOnUiThread {
            presentation?.selectSectionAfterSyncTest()
            nativeRequestUiPanelVisible()
        }
    }

    fun isLocalMuteDuringAvrEnabled(): Boolean =
        sharedServerUiPrefs.getBoolean("mute_headset_during_avr", false)

    fun setLocalMuteDuringAvrEnabled(enabled: Boolean) {
        sharedServerUiPrefs.edit().putBoolean("mute_headset_during_avr", enabled).apply()
        nativeSetLocalMuteDuringAvr(enabled)
    }

    fun savedAudioDelayMs(): Int =
        syncCalibPrefs.getInt("audio_delay_ms", defaultAudioDelayMs).coerceIn(-500, 500)

    fun savedAudioDelayUpdatedAtMs(): Long =
        syncCalibPrefs.getLong("updated_at_ms", 0L).coerceAtLeast(0L)

    private fun persistAudioDelayLocally(delayMs: Int, updatedAtMs: Long, notifyListener: Boolean = true) {
        val clamped = delayMs.coerceIn(-500, 500)
        syncCalibPrefs.edit()
            .putInt("audio_delay_ms", clamped)
            .putLong("updated_at_ms", updatedAtMs.coerceAtLeast(0L))
            .apply()
        nativeSyncCalibrationSet(clamped)
        lastReconciledDelayTs = updatedAtMs
        runOnUiThread {
            if (notifyListener) syncCalibrationListener?.invoke(clamped)
            controlsPresentation?.refreshMovieDelayBar(clamped)
        }
    }

    /** Save audio delay permanently for THIS headset only (independent per headset). */
    fun saveAndSyncAudioDelay(delayMs: Int, onResult: (Int, Long, String) -> Unit) {
        val clamped = delayMs.coerceIn(-500, 500)
        val ts = maxOf(System.currentTimeMillis(), savedAudioDelayUpdatedAtMs() + 1L)
        persistAudioDelayLocally(clamped, ts, notifyListener = false)
        val sign = if (clamped >= 0) "+" else ""
        onResult(clamped, ts, "Saved for this headset ($sign$clamped ms)")
    }

    /** Reconcile local vs server calibration using last-write-wins (newer timestamp beats older). */
    private fun reconcileAudioDelayWithServer(
        client: SharedServerClient,
        serverDelayMs: Int,
        serverUpdatedAtMs: Long,
    ) {
        val localDelay = savedAudioDelayMs()
        val localTs = savedAudioDelayUpdatedAtMs()
        when {
            serverUpdatedAtMs > localTs -> {
                persistAudioDelayLocally(serverDelayMs, serverUpdatedAtMs)
            }
            localTs > serverUpdatedAtMs -> {
                syncScope.launch(Dispatchers.IO) {
                    runCatching { client.setCalibration(localDelay, localTs) }
                        .onSuccess { res ->
                            if (res.updatedAtMs > localTs) {
                                persistAudioDelayLocally(res.audioDelayMs, res.updatedAtMs)
                            }
                        }
                }
            }
        }
    }

    private var virtualDisplay: android.hardware.display.VirtualDisplay? = null
    private var presentation: VRPresentation? = null
    private var xrSessionFocused = false

    private var controlsVirtualDisplay: android.hardware.display.VirtualDisplay? = null
    private var controlsPresentation: VRControlsPresentation? = null

    private var modalVirtualDisplay: android.hardware.display.VirtualDisplay? = null
    var modalPresentation: VRModalPresentation? = null

    private var browserVirtualDisplay: android.hardware.display.VirtualDisplay? = null
    var browserPresentation: VRWebBrowserPresentation? = null
    var browserController: VRBrowserController? = null

    // ==================== TECLADO NATIVO (ver VRPresentation.buildVoidEditText) ====================
    // `nativeKeyboardProxy` e um EditText REAL, anexado direto na janela
    // desta Activity (`addContentView`, nao numa VirtualDisplay) — e o unico
    // jeito de um EditText deste app receber o IME de verdade (ver
    // raciocinio completo em VRPresentation.kt, secao "TECLADO NATIVO").
    // Apps `com.oculus.vr.mode=vr_only` (ver AndroidManifest.xml) nao
    // compositam Views 2D extras da Activity no headset — so a superficie
    // OpenXR e mostrada — entao este proxy nunca aparece visualmente pro
    // usuario; ele so precisa EXISTIR com foco real de janela pra o Horizon
    // OS (com `oculus.software.overlay_keyboard` declarado no manifest)
    // mostrar o teclado do sistema como overlay 3D. NUNCA validado em
    // headset real (sem hardware disponivel nesta sessao) — o mecanismo em
    // si e o mesmo da amostra oficial
    // sdk/meta-openxr-sdk/Samples/XrSamples/XrOverlayKeyboard/java/.../MainActivity.java
    // (inclusive o delay de 300ms antes de focar, "pra garantir que a view
    // ja esta anexada a janela" — copiado de la, nao um numero arbitrario).
    private lateinit var nativeKeyboardProxy: EditText
    private var keyboardMirrorWatcher: TextWatcher? = null
    private var keyboardMirrorTarget: KeyboardBinding? = null
    private var pendingHideRunnable: Runnable? = null

    // Hook de teste (soak test via adb, ver scripts/soak-test.sh): permite disparar
    // playback sem controller, ex. `adb shell am start -n com.tucavr/.VRActivity
    // -e video_path /sdcard/Movies/test.mp4`. Sem isso o soak test só mediria app
    // ocioso, não reprodução de vídeo de fato (o cenário que a DoD pede medir).
    // Atrasado pós-onResume porque a sessão OpenXR nativa (render loop em C++) é
    // inicializada de forma assíncrona pelo NativeActivity — chamar nativePlayVideo
    // cedo demais arrisca chamar antes da textura/surface estarem prontas.
    private var pendingAutoPlayPath: String? = null
    private var pendingAutoPlayScreenMode: Int = -1
    private var autoPlayDispatched = false
    private val autoPlayHandler = android.os.Handler(android.os.Looper.getMainLooper())

    // Poll do erro de load() que falhou (codec nao suportado, etc.) — ver nativeTakeLastPlaybackError.
    private val playbackErrorPoll =
        object : Runnable {
            override fun run() {
                nativeTakeLastPlaybackError()?.let { rawError ->
                    val displayMsg =
                        if (rawError.contains("video/av01", ignoreCase = true) ||
                            rawError.contains("video/x-vnd.on2.vp9", ignoreCase = true) ||
                            rawError.contains("não possui suporte de hardware", ignoreCase = true) ||
                            rawError.contains("nao possui suporte de hardware", ignoreCase = true)
                        ) {
                            getString(R.string.codec_hw_unsupported_error)
                        } else {
                            rawError
                        }
                    Toast.makeText(this@VRActivity, displayMsg, Toast.LENGTH_LONG).show()
                }
                autoPlayHandler.postDelayed(this, PLAYBACK_ERROR_POLL_MS)
            }
        }

    // T9.1-T9.3: unico dono do historico de reproducao neste processo (mesmo
    // ciclo de vida da Activity). `by lazy` porque so e usado depois que a
    // Activity ja existe (primeiro uso real e dentro de playFile/playUrl/
    // playSmb, chamados via VRPresentation apos onCreate).
    val historyTracker: PlaybackHistoryTracker by lazy { PlaybackHistoryTracker(this) }
    val playlistQueueManager: PlaylistQueueManager by lazy { PlaylistQueueManager() }
    val format3dStore: Format3DPreferenceStore by lazy { Format3DPreferenceStore(this) }
    val upscalingStore: UpscalingModeStore by lazy { UpscalingModeStore(this) }
    val thermalMonitor: ThermalMonitor by lazy { ThermalMonitor(this) }
    val screenTransformStore: ScreenTransformStore by lazy { ScreenTransformStore(this) }
    val environmentStore: EnvironmentStore by lazy { EnvironmentStore(this) }

    fun applySavedScreenTransform(environmentId: String = environmentStore.getActiveEnvironment()) {
        val t = screenTransformStore.get(environmentId)
        if (t.isCustomized) {
            nativeSetScreenTransform(t.posX, t.posY, t.posZ, t.scaleX, t.scaleY)
        }
    }

    // Último `quality_reason` visto em updateDebugHud (chamado ~10x/s pelo C++ via JNI) — usado
    // para disparar o Toast de sobrecarga não-térmica só na transição de entrada em
    // GpuOverload/FramePacingLag, não a cada poll (ver updateDebugHud/maybeWarnQualityOverload).
    var lastQualityReasonSeen: String = "NONE"

    private val thermalCallback: (ThermalMonitor.ThermalState) -> Unit = { state ->
        onThermalStateChanged(state)
    }

    private fun onThermalStateChanged(state: ThermalMonitor.ThermalState) {
        nativeSetThermalLevel(state.level.rawLevel)
        controlsPresentation?.onThermalStateChanged(state)

        if (state.actions.contains(ThermalMonitor.ThermalAction.SIMPLIFY_ENVIRONMENT) &&
            state.level >= ThermalMonitor.ThermalLevel.SEVERE
        ) {
            // Em estresse térmico SEVERE, força temporariamente modo OFF para resfriamento da GPU
            nativeSetUpscalingMode(UpscalingModeStore.Mode.OFF.id)
        } else if (state.level <= ThermalMonitor.ThermalLevel.MODERATE) {
            // Restaura o modo preferido quando a temperatura normaliza
            nativeSetUpscalingMode(upscalingStore.get().id)
        }

        // T4.5 / Seção 11: Degradação automática do áudio espacial por nível térmico.
        // MODERATE e acima → SimpleDownmix (modo 2) para reduzir carga de DSP.
        // NORMAL → restaura o modo persistido pelo usuário.
        if (state.level >= ThermalMonitor.ThermalLevel.MODERATE) {
            nativeSetSpatialAudioMode(2) // SimpleDownmix — baixo custo
        } else if (state.level == ThermalMonitor.ThermalLevel.NORMAL) {
            nativeSetSpatialAudioMode(FeatureFlags.getSpatialAudioMode(this))
        }

        if (state.actions.contains(ThermalMonitor.ThermalAction.PAUSE_PLAYBACK)) {
            // T14.1/T14.2: Em nível crítico/shutdown, pausa a reprodução imediatamente para resfriamento
            nativeTogglePlayPause()
            Toast.makeText(this, getString(R.string.thermal_critical_pause), Toast.LENGTH_LONG).show()
        } else if (state.actions.contains(ThermalMonitor.ThermalAction.WARN_USER) && state.level == ThermalMonitor.ThermalLevel.SEVERE) {
            Toast.makeText(this, getString(R.string.thermal_warning_reducing_quality), Toast.LENGTH_SHORT).show()
        }
    }

    /**
     * R-09 (PHASE-0.4-08-VERIFICACAO-PROFUNDA.md): avisa o usuário quando o `QualityController`
     * degrada por sobrecarga de GPU ou frame pacing — motivos não-térmicos que, ao contrário de
     * [onThermalStateChanged], não tinham nenhum feedback fora do HUD de debug. Dispara só na
     * transição de ENTRADA em cada motivo (não a cada chamada de `updateDebugHud`, ~10x/s),
     * comparando contra [lastQualityReasonSeen].
     */
    private fun maybeWarnQualityOverload(qualityReason: String) {
        if (qualityReason != lastQualityReasonSeen) {
            val messageRes =
                when (qualityReason) {
                    "GpuOverload" -> R.string.quality_warning_gpu_overload
                    "FramePacingLag" -> R.string.quality_warning_frame_pacing_lag
                    else -> null
                }
            if (messageRes != null) {
                Toast.makeText(this, getString(messageRes), Toast.LENGTH_SHORT).show()
            }
            lastQualityReasonSeen = qualityReason
        }
    }

    // Fonte da reproducao atual (T-seek-ux) — setado nos 5 entry points de
    // playback abaixo. `PlaybackHistoryTracker.getCurrent()` ja guarda algo
    // parecido, mas ja convertido pro registro achatado do Room (perde
    // host/credenciais); isto aqui e o `PlaybackSource` original, usado
    // pra saber SE/COMO gerar a trilha de thumbnails de preview de arrasto
    // (so SMB/SFTP tem isso, ver NetworkThumbnailGenerator.getScrubStrip).
    var currentPlaybackSource: PlaybackSource? = null
        private set

    var currentMediaMetadata: com.tucavr.filebrowser.MediaMetadata? = null
        private set

    @Volatile
    var isDebugStatsEnabled: Boolean = false
        private set

    var lastMediaProgressCurrent: Float = 0f
        private set
    var lastMediaProgressTotal: Float = 0f
        private set

    fun setDebugStatsEnabled(enabled: Boolean) {
        isDebugStatsEnabled = enabled
        nativeSetDebugStatsEnabled(enabled)
        controlsPresentation?.onDebugStatsFlagChanged(enabled)
    }

    var currentAudioTrackOrdinal: Int = 0

    private fun updateCurrentPlaybackSource(source: PlaybackSource?, initialAudioOrdinal: Int = 0) {
        currentPlaybackSource = source
        currentMediaMetadata = null
        currentAudioTrackOrdinal = initialAudioOrdinal
        if (source != null) {
            CoroutineScope(Dispatchers.IO).launch {
                currentMediaMetadata = com.tucavr.filebrowser.MediaMetadataReader.read(this@VRActivity, source)
            }
        }
        runOnUiThread {
            presentation?.updateMediaState(false, source != null)
        }
    }

    // Ferramenta de debug (ver docs/DEBUGGING.md): troca o ScreenMode de um
    // video JA tocando sem precisar reiniciar o app/relançar o intent, ex.
    // `adb shell am broadcast -a com.tucavr.debug.SET_SCREEN_MODE --ei mode 6`
    // (6 = Sphere180, ver a ordem do enum ScreenMode em vr_player_app.cpp/
    // vr_player_app_vulkan.cpp). So registrado se o app estiver debuggable
    // (`FLAG_DEBUGGABLE` — verdadeiro pro build `debug` do Gradle por
    // padrao) — nunca ativo num APK de release.
    private var debugReceiver: BroadcastReceiver? = null

    // Fonte unica pra "isto e um build debug" — usado tanto pro receiver
    // acima quanto pro HUD de debug (ver updateDebugHud/VRControlsPresentation).
    val isDebuggable: Boolean by lazy {
        (applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
    }

    private fun registerDebugReceiverIfDebuggable() {
        if (!isDebuggable) return

        val receiver =
            object : BroadcastReceiver() {
                override fun onReceive(
                    context: Context,
                    intent: Intent,
                ) {
                    when (intent.action) {
                        ACTION_DEBUG_SET_SCREEN_MODE -> {
                            val mode = intent.getIntExtra(EXTRA_SCREEN_MODE, -1)
                            if (mode >= 0) nativeSetScreenMode(mode)
                        }
                        ACTION_DEBUG_CYCLE_SCREEN_MODE -> nativeCycle3DMode()
                        ACTION_DEBUG_SET_THERMAL_STATUS -> {
                            val status = intent.getIntExtra(EXTRA_THERMAL_STATUS, -1)
                            if (status >= 0) thermalMonitor.simulateThermalStatus(status)
                        }
                        ACTION_DEBUG_SET_ENVIRONMENT -> {
                            val envId = intent.getStringExtra(EXTRA_ENVIRONMENT_ID)
                            if (!envId.isNullOrBlank()) {
                                setVirtualEnvironment(envId)
                            }
                        }
                        ACTION_DEBUG_CAPTURE_FRAME -> {
                            val path = intent.getStringExtra(EXTRA_CAPTURE_PATH) ?: "/sdcard/vr-frame-capture.ppm"
                            nativeRequestFrameCapture(path)
                        }
                        ACTION_DEBUG_SET_CAMERA_OFFSET -> {
                            val yaw = intent.getFloatExtra("yaw", 0.0f)
                            val pitch = intent.getFloatExtra("pitch", 0.0f)
                            val x = intent.getFloatExtra("x", 0.0f)
                            val y = intent.getFloatExtra("y", 0.0f)
                            val z = intent.getFloatExtra("z", 0.0f)
                            nativeSetDebugCameraOffset(yaw, pitch, x, y, z)
                        }
                        // Dispara playback SFTP direto via adb, sem navegar a UI nem
                        // colocar o headset na cabeca — mesmo espirito do EXTRA_AUTO_PLAY_PATH
                        // (ver DEBUGGING.md secao 2 / scripts/soak-test.sh), mas para uma fonte
                        // de rede em vez de arquivo local, ja que EXTRA_AUTO_PLAY_PATH so chama
                        // playFile() (PlaybackSource.LocalFile). Util pra reproduzir sozinho um
                        // cenario de stall de rede de forma automatizada/repetivel.
                        ACTION_DEBUG_PLAY_SFTP -> {
                            val host = intent.getStringExtra(EXTRA_SFTP_HOST)
                            val path = intent.getStringExtra(EXTRA_SFTP_PATH)
                            if (!host.isNullOrBlank() && !path.isNullOrBlank()) {
                                val port = intent.getIntExtra(EXTRA_SFTP_PORT, 22)
                                val fp =
                                    intent.getStringExtra("extra_sftp_fingerprint")
                                        ?: nativeSftpProbeHostKey(host, port).takeIf { !it.startsWith("ERROR:") }
                                val server =
                                    com.tucavr.network.SftpServer(
                                        id = "debug-broadcast",
                                        name = "debug-broadcast",
                                        host = host,
                                        port = port,
                                        username = intent.getStringExtra(EXTRA_SFTP_USER) ?: "",
                                        password = intent.getStringExtra(EXTRA_SFTP_PASSWORD) ?: "",
                                        privateKey = null,
                                        hostKeyFingerprint = fp,
                                    )
                                playSftp(server, path)
                            }
                        }
                    }
                }
            }
        val filter =
            IntentFilter().apply {
                addAction(ACTION_DEBUG_SET_SCREEN_MODE)
                addAction(ACTION_DEBUG_CYCLE_SCREEN_MODE)
                addAction(ACTION_DEBUG_SET_THERMAL_STATUS)
                addAction(ACTION_DEBUG_SET_ENVIRONMENT)
                addAction(ACTION_DEBUG_CAPTURE_FRAME)
                addAction(ACTION_DEBUG_SET_CAMERA_OFFSET)
                addAction(ACTION_DEBUG_PLAY_SFTP)
            }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(receiver, filter, Context.RECEIVER_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(receiver, filter)
        }
        debugReceiver = receiver
    }

    /**
     * Carimba nome + icone + cor na `ActivityManager.TaskDescription` da task.
     *
     * Por que isso existe: o app roda como `vr_only` / [NativeActivity], sem
     * nenhuma janela 2D. As superficies do sistema que listam apps em execucao
     * (recents do Android, e por tabela os paineis do Horizon OS montados em
     * cima dela) leem o rotulo da *task*, nao o `android:label` do pacote —
     * e sem TaskDescription a task de um app sem janela 2D pode acabar
     * renderizada sem nome nenhum ao sair do app. Setar isso explicitamente
     * remove a dependencia de qualquer fallback implicito.
     *
     * O icone so pode ser passado como resource id a partir da API 28 e via
     * `Builder` a partir da 33; abaixo disso resta o construtor so-com-rotulo,
     * que ainda garante a parte que importa aqui (o nome).
     */
    private fun applyTaskDescription() {
        val label = getString(R.string.app_name)
        // setPrimaryColor exige cor 100% opaca — colorBackground e #121212 (alpha FF).
        val primaryColor = com.tucavr.designsystem.VoidTheme.colorBackground
        val description =
            when {
                Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU ->
                    ActivityManager.TaskDescription.Builder()
                        .setLabel(label)
                        .setIcon(R.mipmap.ic_launcher)
                        .setPrimaryColor(primaryColor)
                        .build()

                Build.VERSION.SDK_INT >= Build.VERSION_CODES.P ->
                    @Suppress("DEPRECATION")
                    ActivityManager.TaskDescription(label, R.mipmap.ic_launcher, primaryColor)

                else ->
                    @Suppress("DEPRECATION")
                    ActivityManager.TaskDescription(label)
            }
        setTaskDescription(description)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        barrierOwner = barrierGate.newOwner()
        if (BuildConfig.DEBUG) startDebugSharedAutoJoin()
        if (BuildConfig.DEBUG) {
            try {
                // Keep numeric sync diagnostics app-private but retrievable with
                // `adb shell run-as` on Android versions that restrict Android/data.
                val dir = File(filesDir, "debug")
                if (nativeStartSyncDiagnostics(dir.absolutePath) != 0) {
                    android.util.Log.e("SyncDiagnostics", "Startup worker unavailable")
                }
            } catch (_: Exception) {
                android.util.Log.e("SyncDiagnostics", "Startup initialization failed")
            } catch (_: LinkageError) {
                android.util.Log.e("SyncDiagnostics", "Startup native linkage failed")
            }
        }
        com.tucavr.designsystem.VoidTheme.init(this)

        applyTaskDescription()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            if (!Environment.isExternalStorageManager()) {
                val intent = Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION)
                val uri = Uri.fromParts("package", packageName, null)
                intent.data = uri
                startActivity(intent)
            }
        } else {
            if (checkSelfPermission(android.Manifest.permission.READ_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(arrayOf(android.Manifest.permission.READ_EXTERNAL_STORAGE), 100)
            }
        }

        pendingAutoPlayPath = intent?.getStringExtra(EXTRA_AUTO_PLAY_PATH)
        configureSync(intent)
        pendingAutoPlayScreenMode = intent?.getIntExtra(EXTRA_SCREEN_MODE, -1) ?: -1

        // T11.1: Migra credenciais legadas para o Room / ServerCredentialStore se necessario
        CoroutineScope(Dispatchers.IO).launch {
            LegacyCredentialMigrator(
                this@VRActivity,
                AppDatabase.getInstance(this@VRActivity).savedServerDao(),
                ServerCredentialStore(this@VRActivity),
            ).migrateIfNeeded()
        }

        playlistQueueManager.onPlayItemRequested = { item ->
            playPlaylistItem(item)
        }

        // Ver bloco de comentario acima de `nativeKeyboardProxy`.
        nativeKeyboardProxy = EditText(this)
        addContentView(
            nativeKeyboardProxy,
            ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
            ),
        )

        // KEYBOARD_ACTIVE (ver rust/bridge/src/lib.rs): em vez de uma flag
        // manual setada "na mao" em showNativeKeyboardFor/hideNativeKeyboard
        // (primeira versao desta correcao — fragil, porque o teclado pode
        // fechar por um caminho que NAO passa por `hideNativeKeyboard`, ex.
        // o usuario aperta o botao de fechar do proprio teclado nativo, e a
        // flag ficaria presa em "ativo" pra sempre), usa a visibilidade REAL
        // do IME que o proprio Android/sistema reporta via
        // `WindowInsetsCompat.Type.ime()`. Isso e disparado toda vez que a
        // visibilidade do IME muda de verdade, seja por que caminho for —
        // fonte da verdade unica, nunca dessincroniza.
        ViewCompat.setOnApplyWindowInsetsListener(window.decorView) { _, insets ->
            nativeSetKeyboardActive(insets.isVisible(WindowInsetsCompat.Type.ime()))
            insets
        }

        registerDebugReceiverIfDebuggable()
        EnvironmentRegistry.loadFromAssets(assets)

        // "Buffer estilo YouTube" (ver media_logic::buffer_gate no lado
        // Rust): reporta a RAM total do aparelho uma vez no startup, pra o
        // teto do buffer profundo pausado escalar pelo dispositivo real em
        // vez de um número fixo cravado pro Quest 3 — um eventual aparelho
        // com menos RAM recebe um teto proporcionalmente menor, um com mais
        // RAM fica limitado pelo teto máximo do buffer_gate (mais RAM não
        // significa "guarde dezenas de segundos de vídeo", o compositor VR
        // também disputa essa memória).
        val memoryInfo = ActivityManager.MemoryInfo()
        (getSystemService(ACTIVITY_SERVICE) as ActivityManager).getMemoryInfo(memoryInfo)
        nativeSetDeviceTotalMemoryBytes(memoryInfo.totalMem)

        // Fase 0.4 T5: empurra o modo persistido de Foveated Rendering pro Rust/C++
        val fovMode = FeatureFlags.getFoveatedRenderingMode(this)
        nativeSetFoveationMode(fovMode)
        nativeSetFoveationEnabled(fovMode != 0)

        nativeSetAutoRefreshRate(FeatureFlags.isEnabled(this, FeatureFlags.Flag.AUTO_REFRESH_RATE))

        // Pausar ao sair: empurra preferência inicial de auto-pause para a camada nativa
        nativeSetPauseOnExit(FeatureFlags.isEnabled(this, FeatureFlags.Flag.PAUSE_ON_EXIT))

        // Modo Ambiente: empurra o estado persistido do halo de luz ambiente
        nativeSetAmbientMode(FeatureFlags.isEnabled(this, FeatureFlags.Flag.AMBIENT_MODE))

        // RF-ENV-007: Ajuste de Iluminação e Cor do Ambiente (Fase 0.5 §4)
        nativeSetEnvironmentBrightness(FeatureFlags.getEnvironmentBrightness(this))
        nativeSetScreenGlowIntensity(FeatureFlags.getScreenGlowIntensityFloat(this))
        nativeSetColorTemperature(FeatureFlags.getColorTemperature(this))
        nativeSetNightMode(FeatureFlags.isNightModeEnabled(this))

        // Fase 0.3 Seção 2: empurra o estado persistido do toggle de Passthrough.
        // A capacidade real (extensão XR_FB_passthrough presente) só é conhecida
        // depois que o C++ cria o XrInstance; o painel de controles consulta
        // nativeIsPassthroughSupported() ao ser montado pra habilitar o botão.
        nativeSetPassthroughEnabled(FeatureFlags.isEnabled(this, FeatureFlags.Flag.PASSTHROUGH))
        nativeSetPassthroughStyle(
            FeatureFlags.getPassthroughOpacity(this),
            FeatureFlags.getPassthroughEdgeRendering(this),
        )
        val initialMaskMode = FeatureFlags.getPassthroughMaskMode(this)
        val safeInitialMode =
            if (initialMaskMode == PassthroughMaskMode.PACKED_ALPHA.id) {
                PassthroughMaskMode.OFF.id
            } else {
                initialMaskMode
            }
        nativeSetChromaKeyMode(safeInitialMode)
        if (safeInitialMode == PassthroughMaskMode.CHROMA_KEY.id) {
            nativeSetChromaKeyColor(FeatureFlags.getChromaKeyColor(this))
            nativeSetChromaKeySimilarity(FeatureFlags.getChromaKeySimilarity(this))
            nativeSetChromaKeySmoothness(FeatureFlags.getChromaKeySmoothness(this))
        }

        // Fase 0.3 Seção 3/4: empurra valores persistidos de Áudio Espacial e Head Tracking pro nativo
        nativeSetLocalMuteDuringAvr(isLocalMuteDuringAvrEnabled())
        nativeSyncCalibrationSet(savedAudioDelayMs())
        nativeSetSpatialAudioMode(FeatureFlags.getSpatialAudioMode(this))
        nativeSetSpatialAudioHeadTracking(FeatureFlags.isEnabled(this, FeatureFlags.Flag.SPATIAL_HEAD_TRACKING))
        // T4.4: inicializa o modo screen-locked a partir da preferência persistida
        nativeSetAudioScreenLocked(FeatureFlags.isEnabled(this, FeatureFlags.Flag.SPATIAL_SCREEN_LOCKED))

        // Fase 0.3 Seção 5: empurra valor persistido de Hand Tracking / Gestos pro nativo
        nativeSetHandTrackingEnabled(FeatureFlags.isEnabled(this, FeatureFlags.Flag.HAND_TRACKING))

        // Painel de Estatísticas Técnicas / Stats for Nerds (ver docs/DEBUGGING.md)
        isDebugStatsEnabled = FeatureFlags.isEnabled(this, FeatureFlags.Flag.DEBUG_STATS_PANEL)
        nativeSetDebugStatsEnabled(isDebugStatsEnabled)

        // Issue #100: Geometria dinâmica da superfície cilíndrica da UI e preferências de controle
        val fovDeg = FeatureFlags.getUiPanelFov(this)
        val distanceM = FeatureFlags.getUiPanelDistance(this)
        nativeSetUiPanelGeometry(distanceM, fovDeg)
        nativeSetByButtonAsBack(FeatureFlags.isEnabled(this, FeatureFlags.Flag.BY_BUTTON_AS_BACK))
        nativeSetHoverHapticsEnabled(FeatureFlags.isEnabled(this, FeatureFlags.Flag.HOVER_HAPTICS))

        // F8: ANR e crash nativo (inclusive o abort do ART no teardown Vulkan)
        // não deixam rastro no handler de exceções da JVM abaixo — ApplicationExitInfo
        // é a única fonte pra essas duas classes de morte do processo. Custo: uma leitura no arranque, zero em runtime.
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            com.tucavr.debug.ApplicationExitInfoReporter.checkAndReport(this)
        }

        // N6: Captura de crashes não tratados para arquivo de diagnóstico com session ID
        val previousHandler = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, throwable ->
            val sid = currentSessionId ?: "--------"
            VRLog.e("Crash nao capturado na thread ${thread.name} (sessao $sid)", throwable)
            try {
                val debugDir = getExternalFilesDir("debug")
                if (debugDir != null) {
                    if (!debugDir.exists()) debugDir.mkdirs()
                    val timeStr = java.text.SimpleDateFormat("yyyyMMdd-HHmmss", java.util.Locale.US).format(java.util.Date())
                    val crashFile = File(debugDir, "crash-$sid-$timeStr.txt")
                    java.io.PrintWriter(java.io.FileWriter(crashFile)).use { writer ->
                        writer.println("Session ID: $sid")
                        writer.println("Timestamp: ${System.currentTimeMillis()}")
                        writer.println("Thread: ${thread.name} (ID: ${thread.id})")
                        // D-03: NUNCA interpolar currentPlaybackSource diretamente — o
                        // toString() sintetizado da data class de servidor (Smb/Ftp/Sftp/etc.)
                        // inclui o campo `password` em claro, e este arquivo sai do device via scripts/collect-debug.sh.
                        val (sourceType, sourceRedacted) =
                            com.tucavr.debug.DebugTelemetryExporter
                                .extractSourceInfo(currentPlaybackSource)
                        writer.println("Current Source: $sourceType $sourceRedacted")
                        writer.println("StackTrace:")
                        throwable.printStackTrace(writer)
                    }
                }
            } catch (_: Exception) {
            }
            previousHandler?.uncaughtException(thread, throwable)
        }

        // Upscaling de vídeo (Vulkan MQSR / SGSR1): empurra modo persistido pro nativo
        nativeSetUpscalingMode(upscalingStore.get().id)
    }

    private fun startDebugSharedAutoJoin() {
        check(BuildConfig.DEBUG)
        val command = try { DebugSharedAutoJoin.consume(filesDir) } catch (_: Exception) {
            android.util.Log.w("DebugSharedAutoJoin", "Invalid private command")
            return
        } ?: return
        syncScope.launch {
            val client = try {
                withContext(Dispatchers.IO) {
                    val connected = SharedServerClient.join(command.origin, "tucaVR Quest", command.allowHttp)
                    require(command.matches(connected.session()))
                    connected
                }
            } catch (_: Exception) {
                android.util.Log.w("DebugSharedAutoJoin", "Join or session binding failed")
                return@launch
            }
            if (isDestroyed || isFinishing || sharedClient != null) return@launch
            setSharedPreloadMode(true)
            joinSharedSession(client, command)
            android.util.Log.i("DebugSharedAutoJoin", "Joined bound preloaded session")
        }
    }

    override fun onDestroy() {
        barrierGate.closeOwner(barrierOwner)
        sharedPoll?.cancel()
        sharedClockSamplerBinding?.let(sharedClockSampler::stop)
        sharedClockSamplerBinding = null
        cancelSharedPreload()
        sharedProxy?.close()
        syncClient.stop()
        // R-02: Para o vídeo e decodificadores/áudio nativos antes do teardown nativo
        stopPlayback()

        DebugTelemetryExporter.onSessionEnded()
        debugEventLogWriter.close()
        debugReceiver?.let { unregisterReceiver(it) }
        debugReceiver = null

        // R-01: Desmontagem ordenada e completa das Presentations e VirtualDisplays
        nativeSetBrowserActive(false)
        try {
            browserPresentation?.dismiss()
        } catch (_: Exception) {
        }
        browserPresentation = null
        browserVirtualDisplay?.release()
        browserVirtualDisplay = null
        browserController = null

        try {
            modalPresentation?.dismiss()
        } catch (_: Exception) {
        }
        modalPresentation = null
        modalVirtualDisplay?.release()
        modalVirtualDisplay = null

        try {
            controlsPresentation?.dismiss()
        } catch (_: Exception) {
        }
        controlsPresentation = null
        controlsVirtualDisplay?.release()
        controlsVirtualDisplay = null

        try {
            presentation?.dismiss()
        } catch (_: Exception) {
        }
        presentation = null
        virtualDisplay?.release()
        virtualDisplay = null

        super.onDestroy()
    }

    /**
     * Chamado por [VRPresentation] quando um [KeyboardBinding] (campo de texto do painel VR)
     * ganha foco. Foca o [nativeKeyboardProxy] para abrir o teclado nativo do Meta Quest,
     * pre-preenchido com o texto atual do [target], herda o `inputType` e `imeOptions`,
     * e liga um [TextWatcher] que espelha as alterações de volta para o [target].
     */
    fun showNativeKeyboardFor(target: KeyboardBinding) {
        // Cancela qualquer fechamento de teclado pendente (evita corrida ao alternar entre campos)
        pendingHideRunnable?.let {
            nativeKeyboardProxy.removeCallbacks(it)
            pendingHideRunnable = null
        }

        keyboardMirrorWatcher?.let { nativeKeyboardProxy.removeTextChangedListener(it) }

        keyboardMirrorTarget = target
        nativeKeyboardProxy.inputType = target.inputType
        nativeKeyboardProxy.imeOptions = target.imeOptions

        val currentText = target.currentText()
        nativeKeyboardProxy.setText(currentText)
        nativeKeyboardProxy.setSelection(nativeKeyboardProxy.text.length)

        nativeKeyboardProxy.setOnEditorActionListener { _, actionId, _ ->
            keyboardMirrorTarget?.onImeAction(actionId)
            true
        }

        val watcher =
            object : TextWatcher {
                override fun beforeTextChanged(
                    s: CharSequence?,
                    start: Int,
                    count: Int,
                    after: Int,
                ) {}

                override fun onTextChanged(
                    s: CharSequence?,
                    start: Int,
                    before: Int,
                    count: Int,
                ) {}

                override fun afterTextChanged(s: Editable) {
                    val current = keyboardMirrorTarget ?: return
                    val text = s.toString()
                    if (current.currentText().toString() != text) {
                        val sel = nativeKeyboardProxy.selectionStart.coerceIn(0, text.length)
                        current.onKeyboardText(text, sel)
                    }
                }
            }
        keyboardMirrorWatcher = watcher
        nativeKeyboardProxy.addTextChangedListener(watcher)

        // Delay de 300ms: mesmo valor usado pela amostra oficial (ver
        // comentario na declaracao de `nativeKeyboardProxy`) — sem ele, o
        // `requestFocus()` pode disparar antes da view estar de fato anexada
        // a janela (especialmente na primeira chamada, logo apos onCreate).
        nativeKeyboardProxy.postDelayed({
            nativeKeyboardProxy.requestFocus()
            val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager
            imm.showSoftInput(nativeKeyboardProxy, InputMethodManager.SHOW_IMPLICIT)
        }, 300L)
    }

    /**
     * Sincroniza o texto do proxy da Activity quando o campo do painel sofre alteração
     * programática (ex.: colar, limpar, autocorreção).
     */
    fun syncKeyboardText(binding: KeyboardBinding) {
        if (keyboardMirrorTarget === binding) {
            val text = binding.currentText().toString()
            if (nativeKeyboardProxy.text.toString() != text) {
                keyboardMirrorWatcher?.let { nativeKeyboardProxy.removeTextChangedListener(it) }
                nativeKeyboardProxy.setText(text)
                nativeKeyboardProxy.setSelection(text.length)
                keyboardMirrorWatcher?.let { nativeKeyboardProxy.addTextChangedListener(it) }
            }
        }
    }

    /** Contraparte de [showNativeKeyboardFor] — chamado ao perder foco ou trocar de tela. */
    fun hideNativeKeyboard() {
        keyboardMirrorWatcher?.let { nativeKeyboardProxy.removeTextChangedListener(it) }
        keyboardMirrorWatcher = null
        keyboardMirrorTarget = null

        val runnable =
            object : Runnable {
                override fun run() {
                    nativeKeyboardProxy.clearFocus()
                    val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager
                    imm.hideSoftInputFromWindow(nativeKeyboardProxy.windowToken, 0)
                    if (pendingHideRunnable === this) {
                        pendingHideRunnable = null
                    }
                }
            }
        pendingHideRunnable = runnable
        nativeKeyboardProxy.postDelayed(runnable, 300L)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        configureSync(intent)
        intent.getStringExtra(EXTRA_AUTO_PLAY_PATH)?.let {
            autoPlayGeneration++
            syncAutoPlayHandler.removeCallbacks(syncAutoPlayRunnable)
            pendingSyncAutoPlay = null
            pendingAutoPlayPath = it
            pendingAutoPlayScreenMode = intent.getIntExtra(EXTRA_SCREEN_MODE, -1)
            autoPlayDispatched = false
        }
        intent.getStringExtra(EXTRA_CAPTURE_PATH)?.let { nativeRequestFrameCapture(it) }
        intent.getStringExtra(EXTRA_ENVIRONMENT_ID)?.let { setVirtualEnvironment(it) }
        if (intent.hasExtra("camera_yaw") || intent.hasExtra("camera_x") || intent.hasExtra("camera_z")) {
            val yaw = intent.getFloatExtra("camera_yaw", 0.0f)
            val pitch = intent.getFloatExtra("camera_pitch", 0.0f)
            val x = intent.getFloatExtra("camera_x", 0.0f)
            val y = intent.getFloatExtra("camera_y", 0.0f)
            val z = intent.getFloatExtra("camera_z", 0.0f)
            nativeSetDebugCameraOffset(yaw, pitch, x, y, z)
        }
    }

    override fun onResume() {
        super.onResume()
        syncResumed = true
        syncBase?.let { syncClient.start(it) }
        scheduleSyncAutoPlay()
        val activeEnv = environmentStore.getActiveEnvironment()
        val isPassthrough =
            PassthroughSyncPolicy.isPassthroughActive(
                activeEnvironmentId = activeEnv,
                isFlagEnabled = FeatureFlags.isEnabled(this, FeatureFlags.Flag.PASSTHROUGH),
            )
        nativeSetEnvironment(PassthroughSyncPolicy.resolveEffectiveEnvironment(activeEnv))
        nativeSetPassthroughEnabled(isPassthrough)
        controlsPresentation?.updatePassthroughState(isPassthrough)
        applySavedScreenTransform(activeEnv)
        presentation?.loadFiles()
        thermalMonitor.startMonitoring(callback = thermalCallback)
        pendingAutoPlayPath?.let { path ->
            if (!autoPlayDispatched) {
                autoPlayDispatched = true
                val mode = pendingAutoPlayScreenMode
                val generation = autoPlayGeneration
                autoPlayHandler.postDelayed({
                    if (generation == autoPlayGeneration && syncResumed) {
                        playFile(path)
                        if (mode >= 0) nativeSetScreenMode(mode)
                    } else if (generation == autoPlayGeneration) {
                        autoPlayDispatched = false
                    }
                }, AUTO_PLAY_DELAY_MS)
            }
        }
        autoPlayHandler.post(playbackErrorPoll)
    }

    override fun onPause() {
        super.onPause()
        syncResumed = false
        syncClient.stop()
        syncAutoPlayHandler.removeCallbacks(syncAutoPlayRunnable)
        thermalMonitor.stopMonitoring(thermalCallback)
        autoPlayHandler.removeCallbacks(playbackErrorPoll)
        // R-03: Garante o salvamento do progresso antes da Activity ir a segundo plano
        currentPlaybackSource?.let {
            historyTracker.flushProgress(lastMediaProgressCurrent, lastMediaProgressTotal)
        }
    }

    companion object {
        private const val REQ_AUTO_CALIB_MIC = 1002
        init {
            System.loadLibrary("vrplayer_native")
        }

        // Native controller input arrives on the render thread. Resolve shared
        // playback on the UI thread, just like the on-screen seek controls.
        @JvmStatic
        fun onNativeSeekRequested(activity: VRActivity, position: Float) {
            activity.runOnUiThread {
                if (!activity.isDestroyed && !activity.isFinishing) activity.requestPlaybackSeek(position)
            }
        }

        @JvmStatic
        fun onNativeSyncCalibrationChanged(activity: VRActivity, offsetMs: Int) {
            activity.runOnUiThread {
                val cb = activity.syncCalibrationListener
                if (cb != null) cb.invoke(offsetMs)
                else Toast.makeText(activity, "Audio delay: ${if (offsetMs >= 0) "+" else ""}$offsetMs ms", Toast.LENGTH_SHORT).show()
            }
        }

        @JvmStatic
        fun onNativeScreenTransformChanged(
            activity: VRActivity,
            posX: Float,
            posY: Float,
            posZ: Float,
            scaleX: Float,
            scaleY: Float,
        ) {
            activity.runOnUiThread {
                val currentEnv = activity.environmentStore.getActiveEnvironment()
                activity.screenTransformStore.save(currentEnv, posX, posY, posZ, scaleX, scaleY)
            }
        }

        private const val PICK_VIDEO_REQUEST_CODE = 1001
        private const val PICK_LIVE_CLOCK_POLICY_REQUEST_CODE = 1002

        // Ver hook de auto-play em onCreate/onNewIntent/onResume.
        const val EXTRA_AUTO_PLAY_PATH = "video_path"
        const val EXTRA_SCREEN_MODE = "screen_mode"
        const val EXTRA_CAPTURE_PATH = "capture_path"

        // Ver registerDebugReceiverIfDebuggable — troca o ScreenMode ou simula status termico
        // de um video ja tocando via adb, sem relançar o intent/autoplay acima.
        const val ACTION_DEBUG_SET_SCREEN_MODE = "com.tucavr.debug.SET_SCREEN_MODE"
        const val ACTION_DEBUG_CYCLE_SCREEN_MODE = "com.tucavr.debug.CYCLE_SCREEN_MODE"
        const val ACTION_DEBUG_SET_THERMAL_STATUS = "com.tucavr.debug.SET_THERMAL_STATUS"
        const val EXTRA_THERMAL_STATUS = "status"
        const val ACTION_DEBUG_SET_ENVIRONMENT = "com.tucavr.debug.SET_ENVIRONMENT"
        const val EXTRA_ENVIRONMENT_ID = "environment_id"
        const val ACTION_DEBUG_CAPTURE_FRAME = "com.tucavr.debug.CAPTURE_FRAME"
        const val ACTION_DEBUG_SET_CAMERA_OFFSET = "com.tucavr.debug.SET_CAMERA_OFFSET"

        // Ver ACTION_DEBUG_PLAY_SFTP em registerDebugReceiverIfDebuggable — playback SFTP
        // automatizado via adb, sem depender do headset estar sendo usado.
        const val ACTION_DEBUG_PLAY_SFTP = "com.tucavr.debug.PLAY_SFTP"
        const val EXTRA_SFTP_HOST = "host"
        const val EXTRA_SFTP_PORT = "port"
        const val EXTRA_SFTP_PATH = "path"
        const val EXTRA_SFTP_USER = "user"
        const val EXTRA_SFTP_PASSWORD = "password"
        private const val AUTO_PLAY_DELAY_MS = 3000L
        private const val PLAYBACK_ERROR_POLL_MS = 1000L

        // Dimensões nominais dos VirtualDisplays de UI e Controles (devem bater com o nativo C++).
        const val UI_DISPLAY_WIDTH = 1920
        const val UI_DISPLAY_HEIGHT = 960
        const val CONTROLS_DISPLAY_WIDTH = 1582
        const val CONTROLS_DISPLAY_HEIGHT = 800
        const val MODAL_DISPLAY_WIDTH = 1024
        const val MODAL_DISPLAY_HEIGHT = 768
        const val BROWSER_DISPLAY_WIDTH = 2560
        const val BROWSER_DISPLAY_HEIGHT = 1440

        @JvmStatic
        fun openFilePicker(activity: VRActivity) {
            activity.runOnUiThread {
                val intent =
                    Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "video/*"
                    }
                activity.startActivityForResult(intent, PICK_VIDEO_REQUEST_CODE)
            }
        }

        @JvmStatic
        fun setupVirtualDisplay(
            activity: VRActivity,
            surface: Surface,
            width: Int,
            height: Int,
        ) {
            activity.runOnUiThread {
                val displayManager = activity.getSystemService(Context.DISPLAY_SERVICE) as DisplayManager
                activity.virtualDisplay =
                    displayManager.createVirtualDisplay(
                        "VR_UI_Display",
                        width, height, 160,
                        surface,
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION,
                    )

                activity.virtualDisplay?.display?.let { display ->
                    activity.presentation = VRPresentation(activity, display, activity)
                    activity.presentation?.show()
                    if (activity.xrSessionFocused) activity.presentation?.onXrSessionFocused()
                }
            }
        }

        @JvmStatic
        fun onXrSessionFocused(activity: VRActivity) {
            activity.runOnUiThread {
                activity.xrSessionFocused = true
                activity.presentation?.onXrSessionFocused()
            }
        }

        private var lastDownTime: Long = 0

        @JvmStatic
        fun dispatchVRTouch(
            activity: VRActivity,
            x: Float,
            y: Float,
            action: Int,
        ) {
            activity.runOnUiThread {
                val now = android.os.SystemClock.uptimeMillis()
                if (action == android.view.MotionEvent.ACTION_DOWN) {
                    lastDownTime = now
                }

                val downTime = if (lastDownTime == 0L) now else lastDownTime
                val scaledX = (x * UI_DISPLAY_WIDTH.toFloat()).coerceIn(0f, UI_DISPLAY_WIDTH.toFloat())
                val scaledY = (y * UI_DISPLAY_HEIGHT.toFloat()).coerceIn(0f, UI_DISPLAY_HEIGHT.toFloat())
                val event =
                    android.view.MotionEvent.obtain(
                        downTime,
                        now,
                        action,
                        scaledX,
                        scaledY,
                        0,
                    )

                event.source = android.view.InputDevice.SOURCE_TOUCHSCREEN

                if (action == android.view.MotionEvent.ACTION_HOVER_MOVE) {
                    activity.presentation?.dispatchGenericMotionEvent(event)
                } else {
                    activity.presentation?.dispatchTouchEvent(event)
                }

                event.recycle()

                if (action == android.view.MotionEvent.ACTION_UP) {
                    lastDownTime = 0L
                }
            }
        }

        @JvmStatic
        fun dispatchVRScroll(
            activity: VRActivity,
            x: Float,
            y: Float,
            scrollDeltaY: Float,
        ) {
            activity.runOnUiThread {
                activity.presentation?.dispatchScroll(x, y, scrollDeltaY)
            }
        }

        @JvmStatic
        fun setupControlsVirtualDisplay(
            activity: VRActivity,
            surface: Surface,
            width: Int,
            height: Int,
        ) {
            activity.runOnUiThread {
                val displayManager = activity.getSystemService(Context.DISPLAY_SERVICE) as DisplayManager
                activity.controlsVirtualDisplay =
                    displayManager.createVirtualDisplay(
                        "VR_Controls_Display",
                        width, height, 160,
                        surface,
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION,
                    )

                activity.controlsVirtualDisplay?.display?.let { display ->
                    activity.controlsPresentation =
                        VRControlsPresentation(activity, display, activity) {
                            activity.requestPlaybackToggle()
                        }
                    activity.controlsPresentation?.show()
                }
            }
        }

        private var lastControlsDownTime: Long = 0

        @JvmStatic
        fun dispatchControlsVRTouch(
            activity: VRActivity,
            x: Float,
            y: Float,
            action: Int,
        ) {
            activity.runOnUiThread {
                val now = android.os.SystemClock.uptimeMillis()
                if (action == android.view.MotionEvent.ACTION_DOWN) {
                    lastControlsDownTime = now
                }

                val downTime = if (lastControlsDownTime == 0L) now else lastControlsDownTime
                val event =
                    android.view.MotionEvent.obtain(
                        downTime,
                        now,
                        action,
                        x * CONTROLS_DISPLAY_WIDTH.toFloat(),
                        y * CONTROLS_DISPLAY_HEIGHT.toFloat(),
                        0,
                    )

                event.source = android.view.InputDevice.SOURCE_TOUCHSCREEN

                if (action == android.view.MotionEvent.ACTION_HOVER_MOVE) {
                    activity.controlsPresentation?.dispatchGenericMotionEvent(event)
                } else {
                    activity.controlsPresentation?.dispatchTouchEvent(event)
                }

                event.recycle()

                if (action == android.view.MotionEvent.ACTION_UP) {
                    lastControlsDownTime = 0L
                }
            }
        }

        @JvmStatic
        fun setupModalVirtualDisplay(
            activity: VRActivity,
            surface: Surface,
            width: Int,
            height: Int,
        ) {
            activity.runOnUiThread {
                val displayManager = activity.getSystemService(Context.DISPLAY_SERVICE) as DisplayManager
                activity.modalVirtualDisplay =
                    displayManager.createVirtualDisplay(
                        "VR_Modal_Display",
                        width, height, 160,
                        surface,
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION,
                    )

                activity.modalVirtualDisplay?.display?.let { display ->
                    activity.modalPresentation = VRModalPresentation(activity, display, activity)
                    activity.modalPresentation?.show()
                }
            }
        }

        private var lastModalDownTime: Long = 0

        @JvmStatic
        fun dispatchModalVRTouch(
            activity: VRActivity,
            x: Float,
            y: Float,
            action: Int,
        ) {
            activity.runOnUiThread {
                val now = android.os.SystemClock.uptimeMillis()
                if (action == android.view.MotionEvent.ACTION_DOWN) {
                    lastModalDownTime = now
                }

                val downTime = if (lastModalDownTime == 0L) now else lastModalDownTime
                val event =
                    android.view.MotionEvent.obtain(
                        downTime,
                        now,
                        action,
                        x * MODAL_DISPLAY_WIDTH.toFloat(),
                        y * MODAL_DISPLAY_HEIGHT.toFloat(),
                        0,
                    )

                event.source = android.view.InputDevice.SOURCE_TOUCHSCREEN

                if (action == android.view.MotionEvent.ACTION_HOVER_MOVE) {
                    activity.modalPresentation?.dispatchGenericMotionEvent(event)
                } else {
                    activity.modalPresentation?.dispatchTouchEvent(event)
                }

                event.recycle()

                if (action == android.view.MotionEvent.ACTION_UP) {
                    lastModalDownTime = 0L
                }
            }
        }

        @JvmStatic
        fun dispatchModalVRScroll(
            activity: VRActivity,
            x: Float,
            y: Float,
            scrollDeltaY: Float,
        ) {
            activity.runOnUiThread {
                activity.modalPresentation?.dispatchScroll(x, y, scrollDeltaY)
            }
        }

        @JvmStatic
        fun setupBrowserVirtualDisplay(
            activity: VRActivity,
            surface: Surface,
            width: Int,
            height: Int,
        ) {
            activity.runOnUiThread {
                if (activity.isDestroyed || activity.isFinishing) return@runOnUiThread
                val displayManager = activity.getSystemService(Context.DISPLAY_SERVICE) as DisplayManager
                val dpi = VRBrowserController.DEFAULT_DPI
                activity.browserVirtualDisplay =
                    displayManager.createVirtualDisplay(
                        "VR_Browser_Display",
                        width, height, dpi,
                        surface,
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_PRESENTATION,
                    )

                activity.browserVirtualDisplay?.display?.let { display ->
                    val controller = VRBrowserController(activity, width, height, dpi)
                    activity.browserController = controller
                    activity.browserPresentation =
                        VRWebBrowserPresentation(
                            context = activity,
                            display = display,
                            browserController = controller,
                        )
                    activity.browserPresentation?.show()
                }
            }
        }

        private var lastBrowserDownTime: Long = 0

        @JvmStatic
        fun dispatchBrowserTouch(
            activity: VRActivity,
            normX: Float,
            normY: Float,
            action: Int,
        ) {
            activity.runOnUiThread {
                val now = android.os.SystemClock.uptimeMillis()
                if (action == android.view.MotionEvent.ACTION_DOWN) {
                    lastBrowserDownTime = now
                }

                val downTime = if (lastBrowserDownTime == 0L) now else lastBrowserDownTime
                val event =
                    MotionEvent.obtain(
                        downTime,
                        now,
                        action,
                        normX * BROWSER_DISPLAY_WIDTH.toFloat(),
                        normY * BROWSER_DISPLAY_HEIGHT.toFloat(),
                        0,
                    )

                event.source = InputDevice.SOURCE_TOUCHSCREEN

                if (action == android.view.MotionEvent.ACTION_HOVER_MOVE) {
                    activity.browserPresentation?.dispatchGenericMotionEvent(event)
                } else {
                    activity.browserPresentation?.dispatchTouchEvent(event)
                }

                event.recycle()

                if (action == MotionEvent.ACTION_UP) {
                    lastBrowserDownTime = 0L
                }
            }
        }

        @JvmStatic
        fun dispatchBrowserScroll(
            activity: VRActivity,
            normX: Float,
            normY: Float,
            scrollDeltaY: Float,
        ) {
            activity.runOnUiThread {
                activity.browserPresentation?.dispatchScroll(normX, normY, scrollDeltaY)
            }
        }

        @JvmStatic
        fun dismissModalFromNative(activity: VRActivity) {
            activity.runOnUiThread {
                activity.onModalDismissedFromNative()
                activity.modalPresentation?.dismissModal()
            }
        }

        @JvmStatic
        fun handleBackFromNative(activity: VRActivity): Boolean {
            val latch = java.util.concurrent.CountDownLatch(1)
            var handled = false
            activity.runOnUiThread {
                try {
                    if (activity.controlsPresentation?.hasOpenPopup() == true) {
                        handled = activity.controlsPresentation?.dismissOpenPopup() ?: false
                    } else if (activity.modalPresentation?.isShowing == true) {
                        activity.onModalDismissedFromNative()
                        activity.modalPresentation?.dismissModal()
                        handled = true
                    } else {
                        handled = activity.presentation?.handleBack() ?: false
                    }
                } finally {
                    latch.countDown()
                }
            }
            try {
                latch.await(100, java.util.concurrent.TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
            return handled
        }

        @JvmStatic
        fun updateMediaProgress(
            activity: VRActivity,
            currentSec: Float,
            totalSec: Float,
        ) {
            activity.runOnUiThread {
                activity.lastMediaProgressCurrent = currentSec
                activity.lastMediaProgressTotal = totalSec
                activity.controlsPresentation?.updateProgress(currentSec, totalSec)
                activity.presentation?.updatePlaybackProgress(currentSec, totalSec)
                // T9.2: mesmo hook que ja existia para a UI de controles —
                // chamado pelo C++ via JNI ~10x/segundo (ver
                // native/src/vr_player_app.cpp, `frameCount % 6 == 0` a
                // 60fps). O throttle de ~10s vive dentro do proprio
                // PlaybackHistoryTracker (PlaybackProgressThrottle) — aqui
                // so repassamos toda chamada, sem decidir throttle nesta
                // camada. Rodar dentro do mesmo runOnUiThread (em vez de
                // direto na thread JNI) mantem a mutacao do estado interno
                // do tracker (throttle/`current`) single-threaded, evitando
                // uma corrida de dados sem precisar de sincronizacao extra.
                activity.historyTracker.onProgress(currentSec, totalSec)
                activity.playlistQueueManager.onPlaybackProgress(currentSec, totalSec)
            }
        }

        /**
         * "Buffer estilo YouTube" (ver media_logic::buffer_gate no lado
         * Rust): segundos de video ja bufferizados a frente do ponteiro de
         * reproducao, chamado na mesma cadencia de updateMediaProgress
         * (~10x/s). Alimenta a barra cinza (secondaryProgress) do SeekBar em
         * VRControlsPresentation — mesmo indicador que o YouTube usa.
         */
        @JvmStatic
        fun updateBufferedProgress(
            activity: VRActivity,
            bufferedAheadSec: Float,
        ) {
            activity.runOnUiThread {
                activity.controlsPresentation?.updateBufferedProgress(bufferedAheadSec)
            }
        }

        /**
         * Feedback de loading/play-pause — mesmo padrao/cadencia de
         * updateMediaProgress (chamado ~10x/s pelo C++ via JNI), mas SEM o
         * gate de `total > 0`: precisa dar sinal ja no primeiro load, antes
         * de qualquer duracao ser conhecida (ver comentario no C++). Estado
         * real da sessao Rust, nao um espelho otimista de cliques no
         * Kotlin — reage tambem a play/pause disparado pelo botao do
         * controle VR (ver toggle_video_state em vr_player_app.cpp).
         */
        @JvmStatic
        fun updateMediaState(
            activity: VRActivity,
            isLoading: Boolean,
            isPlaying: Boolean,
        ) {
            activity.runOnUiThread {
                activity.controlsPresentation?.updateMediaState(isLoading, isPlaying)
                activity.presentation?.updateMediaState(isLoading, isPlaying)
            }
        }

        // Estatísticas de debug (ver docs/DEBUGGING.md)
        @JvmStatic
        fun updateDebugHud(
            activity: VRActivity,
            text: String,
        ) {
            val sid = activity.currentSessionId
            if (sid != null) {
                val elapsed =
                    if (activity.sessionStartRealtimeMs > 0L) {
                        (android.os.SystemClock.elapsedRealtime() - activity.sessionStartRealtimeMs) / 1000f
                    } else {
                        0f
                    }
                DebugTelemetryExporter.recordHudSample(
                    context = activity,
                    sessionId = sid,
                    hudText = text,
                    source = activity.currentPlaybackSource,
                    elapsedSeconds = elapsed,
                )
            }

            val parsedStats = com.tucavr.debug.DebugStatsParser.parse(text)
            if (parsedStats != null) {
                if (sid != null) {
                    activity.debugEventLogWriter.recordSample(sid, parsedStats, System.currentTimeMillis())
                }
                activity.runOnUiThread {
                    activity.controlsPresentation?.updateQualityBadge(parsedStats.qualityLevel, parsedStats.qualityReason)
                    activity.maybeWarnQualityOverload(parsedStats.qualityReason)
                }
            }

            if (!activity.isDebugStatsEnabled) return
            activity.runOnUiThread {
                activity.modalPresentation?.updateDebugStats(text)
                activity.presentation?.updateFullDebugStats(text)
                activity.statsTelemetryListeners.forEach { it(text) }
            }
        }
    }

    override fun onActivityResult(
        requestCode: Int,
        resultCode: Int,
        data: Intent?,
    ) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == PICK_LIVE_CLOCK_POLICY_REQUEST_CODE) {
            if (resultCode != RESULT_OK) return
            val uri = data?.data
            if (uri == null) {
                Toast.makeText(
                    this,
                    R.string.settings_shared_audio_policy_import_failed,
                    Toast.LENGTH_LONG,
                ).show()
                return
            }
            val raw = runCatching { readLiveAudioClockPolicy(uri) }.getOrNull()
            if (raw == null || !LiveStartClockPolicyStore.install(filesDir, raw)) {
                Toast.makeText(
                    this,
                    R.string.settings_shared_audio_policy_import_failed,
                    Toast.LENGTH_LONG,
                ).show()
            } else {
                Toast.makeText(
                    this,
                    R.string.settings_shared_audio_policy_imported,
                    Toast.LENGTH_LONG,
                ).show()
            }
            presentation?.refreshLiveAudioDebugControls()
            return
        }
        if (requestCode == PICK_VIDEO_REQUEST_CODE && resultCode == RESULT_OK) {
            data?.data?.let { uri ->
                processVideoUri(uri)
            }
        }
    }

    private fun readLiveAudioClockPolicy(uri: Uri): String {
        val input = contentResolver.openInputStream(uri) ?: throw IOException("Unable to open policy file")
        val bytes = ByteArrayOutputStream()
        input.use { stream ->
            val buffer = ByteArray(512)
            while (true) {
                val count = stream.read(buffer)
                if (count < 0) break
                if (bytes.size() + count > 2048) throw IOException("Clock policy file is too large")
                bytes.write(buffer, 0, count)
            }
        }
        return Charsets.UTF_8.newDecoder()
            .onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT)
            .decode(ByteBuffer.wrap(bytes.toByteArray()))
            .toString()
    }

    @Volatile
    var currentSessionId: String? = null
        private set

    @Volatile
    private var sessionStartRealtimeMs: Long = 0L

    // F6: log de eventos por sessão — ver com.tucavr.debug.DebugEventLog.
    private val debugEventLogWriter by lazy { com.tucavr.debug.DebugEventLogWriter(this) }

    private fun startSession(source: PlaybackSource) {
        val sessionId = java.util.UUID.randomUUID().toString().replace("-", "").take(8)
        currentSessionId = sessionId
        sessionStartRealtimeMs = android.os.SystemClock.elapsedRealtime()
        VRLog.activeSessionId = sessionId
        val (sourceType, sourceRedacted) = com.tucavr.debug.DebugTelemetryExporter.extractSourceInfo(source)
        VRLog.i("Starting playback session $sessionId for $sourceType $sourceRedacted")
        nativeSetSessionId(sessionId)
        ambientAudioManager.setDucked(true)
        // T7.6: informa o idioma do sistema para a auto-selecao de faixa de
        // legenda embutida (aplicada no proximo load nativo, se o usuario nao
        // tiver escolhido uma faixa manualmente).
        nativeSetPreferredSubtitleLanguage(java.util.Locale.getDefault().toLanguageTag())
    }

    // T9.1-T9.3: os 3 entry points de playback (playFile/playUrl/playSmb) sao
    // exatamente onde path/titulo/fonte estao disponiveis para popular o
    // historico — chamam `historyTracker.startTracking` ANTES de iniciar a
    // reproducao nativa. `resumeAtMs` (T9.3, opcional, do prompt "Retomar de
    // XX:XX?" — ver VRPresentation.renderResumePrompt) vai direto como
    // posicao inicial pro load nativo (rust/core/src/playback.rs::load_at ja
    // faz seek + pre-roll durante a ABERTURA), em vez do antigo padrao de
    // carregar do zero e soh depois agendar um segundo nativeSeekVideo com
    // delay fixo — isso fazia DOIS carregamentos completos por resume (mais
    // lento) e, se o usuario trocasse de video antes do delay expirar, o
    // seek atrasado disparava contra a sessao NOVA (ja de outro video).

    private fun applyFormat3dOverride(source: PlaybackSource) {
        val cached = format3dStore.get(source.historyKey())
        nativeSetScreenModeOverride(cached ?: -1)
        applyPassthroughMaskForSource(source)
    }

    private fun applyPassthroughMaskForSource(source: PlaybackSource) {
        val title = resolveSourceTitle(source)
        if (PackedAlphaDetector.isPackedAlpha(title)) {
            // Se o arquivo contiver convenção _alpha (DeoVR/HereSphere), ativa Packed Alpha (modo 2)
            nativeSetChromaKeyMode(PassthroughMaskMode.PACKED_ALPHA.id)
            nativeSetChromaKeySimilarity(FeatureFlags.getPackedAlphaOpacityMultiplier(this))
            nativeSetChromaKeySmoothness(FeatureFlags.getPackedAlphaCutoff(this))
            nativeSetChromaKeyColor(FeatureFlags.getPackedAlphaChoke(this))
        } else {
            // Vídeo padrão sem convenção packed alpha no nome:
            // Só ativa máscara se o usuário tiver configurado Chroma Key (modo 1).
            // Packed Alpha (modo 2) NUNCA é ativado automaticamente para vídeos normais,
            // pois amostra as quinas/cunhas do vídeo e causaria artefatos visuais graves (cruz preta e distorção).
            val userMode = FeatureFlags.getPassthroughMaskMode(this)
            val effectiveMode =
                if (userMode == PassthroughMaskMode.PACKED_ALPHA.id) {
                    PassthroughMaskMode.OFF.id
                } else {
                    userMode
                }
            nativeSetChromaKeyMode(effectiveMode)
            if (effectiveMode == PassthroughMaskMode.CHROMA_KEY.id) {
                nativeSetChromaKeyColor(FeatureFlags.getChromaKeyColor(this))
                nativeSetChromaKeySimilarity(FeatureFlags.getChromaKeySimilarity(this))
                nativeSetChromaKeySmoothness(FeatureFlags.getChromaKeySmoothness(this))
            }
        }
    }

    fun isCurrentVideoPackedAlpha(): Boolean =
        currentPlaybackSource?.let { src ->
            PackedAlphaDetector.isPackedAlpha(resolveSourceTitle(src))
        } ?: false

    internal fun resolveSourceTitle(src: PlaybackSource): String =
        when (src) {
            is PlaybackSource.LocalFile -> File(src.path).name
            is PlaybackSource.Http -> src.url
            is PlaybackSource.Smb -> src.path.substringAfterLast("/")
            is PlaybackSource.Ftp -> src.path.substringAfterLast("/")
            is PlaybackSource.Sftp -> src.path.substringAfterLast("/")
            is PlaybackSource.Nfs -> src.path.substringAfterLast("/")
            is PlaybackSource.Dlna -> src.title
            is PlaybackSource.Webdav -> src.path.substringAfterLast("/")
        }

    fun playFile(
        filePath: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val resolvedSize = if (sizeBytes > 0L) sizeBytes else runCatching { File(filePath).length() }.getOrDefault(0L)
        val source = PlaybackSource.LocalFile(filePath, resolvedSize)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = File(filePath).name)
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        consumeLabAudio(filePath)
        nativePlayVideo(filePath, (resumeAtMs ?: 0L) / 1000f)
        requestUiPanelHidden()
    }

    // T7: URL HTTP(S) reusa o mesmo entry point que arquivo local — o
    // Demuxer (Rust) despacha por esquema (ver rust/core/src/demuxer.rs).
    fun playUrl(
        url: String,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Http(url)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = url)
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        nativePlayVideo(url, (resumeAtMs ?: 0L) / 1000f)
        requestUiPanelHidden()
    }

    // T6.4: playback SMB tem entry point JNI dedicado porque as credenciais
    // vao como parametros separados, nunca uma URI unica com senha embutida
    // cruzando a fronteira JNI (ver nota em rust/bridge/src/lib.rs).
    fun playSmb(
        server: com.tucavr.network.SmbServer,
        path: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Smb(server, path, sizeBytes)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = path.substringAfterLast('/'))
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        nativePlaySmb(
            server.host,
            server.port,
            server.share,
            path,
            server.username,
            server.password,
            server.domain,
            (resumeAtMs ?: 0L) / 1000f,
        )
        requestUiPanelHidden()
    }

    // T6.4: mesma logica de playSmb acima, so que sem `share`/`domain` (FTP
    // nao tem esses conceitos).
    fun playFtp(
        server: com.tucavr.network.FtpServer,
        path: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Ftp(server, path, sizeBytes)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = path.substringAfterLast('/'))
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        nativePlayFtp(server.host, server.port, path, server.username, server.password, (resumeAtMs ?: 0L) / 1000f)
        requestUiPanelHidden()
    }

    // T6.4: mesma logica acima, com `privateKey` (conteudo PEM, ver
    // `com.tucavr.network.SftpServer`) no lugar de `share`/`domain`.
    fun playSftp(
        server: com.tucavr.network.SftpServer,
        path: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Sftp(server, path, sizeBytes)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = path.substringAfterLast('/'))
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        nativePlaySftp(
            server.host,
            server.port,
            path,
            server.username,
            server.password,
            server.privateKey ?: "",
            server.hostKeyFingerprint ?: "",
            (resumeAtMs ?: 0L) / 1000f,
        )
        requestUiPanelHidden()
    }

    // T5.4: playback NFS
    fun playNfs(
        server: com.tucavr.network.SavedServer,
        path: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Nfs(server, path, sizeBytes)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = path.substringAfterLast('/'))
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        nativePlayNfs(server.host, server.port, server.path, path, 3, (resumeAtMs ?: 0L) / 1000f)
        requestUiPanelHidden()
    }

    // T7.4: playback DLNA
    fun playDlna(
        server: com.tucavr.network.SavedServer,
        title: String,
        url: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Dlna(server, title, url, sizeBytes)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = title)
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)
        nativePlayVideo(url, (resumeAtMs ?: 0L) / 1000f)
        requestUiPanelHidden()
    }

    // T3.2/T3.4: playback WebDAV
    fun playWebdav(
        server: com.tucavr.network.SavedServer,
        path: String,
        sizeBytes: Long = 0L,
        resumeAtMs: Long? = null,
    ) {
        val source = PlaybackSource.Webdav(server, path, sizeBytes)
        updateCurrentPlaybackSource(source)
        startSession(source)
        historyTracker.startTracking(source, title = path.substringAfterLast('/'))
        controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
        applyFormat3dOverride(source)

        val password = com.tucavr.network.ServerCredentialStore(this).getPassword(server.id)
        var useHttps = false
        var acceptInvalidCerts = false
        if (!server.extraJson.isNullOrEmpty()) {
            try {
                val json = org.json.JSONObject(server.extraJson)
                useHttps = json.optBoolean("useHttps", false)
                acceptInvalidCerts = json.optBoolean("acceptInvalidCerts", false)
            } catch (e: Exception) {
                // Ignora erro de parse, usa defaults
            }
        }

        nativePlayWebdav(
            server.host,
            server.port,
            server.path,
            path,
            server.username,
            password,
            useHttps,
            acceptInvalidCerts,
            (resumeAtMs ?: 0L) / 1000f,
        )
        requestUiPanelHidden()
    }

    private fun processVideoUri(uri: Uri) {
        try {
            val pfd = contentResolver.openFileDescriptor(uri, "r")
            if (pfd != null) {
                val fd = pfd.detachFd()
                val fdPath = "/proc/self/fd/$fd"
                val source = PlaybackSource.LocalFile(fdPath, 0L)
                updateCurrentPlaybackSource(source)
                controlsPresentation?.updateTitle(currentPlaybackSource?.let { resolveSourceTitle(it) } ?: "Desconhecido")
                applyFormat3dOverride(source)
                nativePlayVideo(fdPath, 0f)
            }
        } catch (e: Exception) {
            e.printStackTrace()
        }
    }

    /**
     * Encerra a reprodução do vídeo atual: salva a posição no histórico,
     * para o pipeline nativo de áudio/decodificação/renderização, oculta
     * a barra de controles e reabre o painel Home (navegador de arquivos).
     */
    fun stopPlayback() {
        runOnUiThread {
            val activeShared = sharedClient
            if (activeShared != null) {
                // Closing the video player must NOT disconnect from the 3D Syncplayer server.
                val closingMediaId = sharedMediaId
                dismissedSharedMediaId = closingMediaId
                if (closingMediaId != null) {
                    pendingStopMediaId = closingMediaId
                    pendingStopUntilMs = android.os.SystemClock.elapsedRealtime() + 3_000L
                }
                syncTestDismissedForPlay = true
                if (syncTestOverlayActive) setSyncTestOverlayActive(false)
                val liveId = liveQuestId
                if (liveId != null) stopLiveQuest(activeShared, liveId, "user_close_video")
                cancelSharedLabAudio()
                if (sharedPreloadOpenRequest > 0L) nativePausePreloaded(sharedPreloadOpenRequest)
                if (sharedStreamingOpenRequest > 0L) nativePausePreloaded(sharedStreamingOpenRequest)
                sharedSourcePath = null
                sharedMediaId = null
                sharedPreloadOpened = false
                sharedPreloadOpenRequest = 0L
                sharedStreamingOpenRequest = 0L
                sharedProxy?.close()
                sharedProxy = null
                syncScope.launch(Dispatchers.IO) {
                    runCatching {
                        val st = activeShared.session()
                        if (st.playing || st.questAudioPhase != null) {
                            activeShared.update(
                                playing = false,
                                expectedRevision = st.revision,
                                readinessRequired = false,
                            )
                        }
                    }
                }
            }
            ambientAudioManager.setDucked(false)
            currentPlaybackSource?.let {
                historyTracker.flushProgress(lastMediaProgressCurrent, lastMediaProgressTotal)
            }
            historyTracker.stopTracking()
            updateCurrentPlaybackSource(null)
            currentSessionId = null
            sessionStartRealtimeMs = 0L
            VRLog.activeSessionId = null
            DebugTelemetryExporter.onSessionEnded()
            debugEventLogWriter.close()
            lastMediaProgressCurrent = 0f
            lastMediaProgressTotal = 0f
            nativeStopVideo()
            controlsPresentation?.resetPlaybackState()
            // Se a Activity estiver finalizando ou destruída, não tenta recarregar painéis
            if (!isFinishing && !isDestroyed) {
                nativeRequestUiPanelVisible()
                presentation?.popPlayer()
                presentation?.loadFiles()
                presentation?.onPlaybackStopped()
                if (activeShared != null) {
                    presentation?.selectSectionAfterSyncTest()
                }
            }
        }
    }

    external fun nativePlayVideo(
        path: String,
        startTimeSec: Float,
    )

    external fun nativeStopVideo()

    external fun nativeTogglePlayPause()

    external fun nativeSeekVideo(positionSeconds: Float)

    external fun nativeSetVolume(volume: Float)

    external fun nativeSetAutoRefreshRate(enabled: Boolean)

    external fun nativeSetSpeed(speed: Float)

    external fun nativeCycleAudioTrack()

    // T1.4/T1.5: modo de exibicao 3D (ver ScreenMode em
    // native/src/vr_player_app.cpp e a codificacao em rust/bridge/src/lib.rs)
    // e swap-eyes. Chamadas baratas (so um atomic no lado Rust, sem I/O) —
    // seguro chamar direto da UI thread, sem coroutine/Dispatchers.IO.
    external fun nativeCycle3DMode(): Int

    external fun nativeGet3DMode(): Int

    external fun nativeSetScreenMode(mode: Int)

    external fun nativeSetScreenModeOverride(mode: Int)

    external fun nativeToggleSwapEyes(): Int

    external fun nativeGetSwapEyes(): Int

    external fun nativeRequestUiPanelVisible()

    external fun nativeRequestUiPanelHidden()

    fun requestUiPanelHidden() {
        nativeRequestUiPanelHidden()
    }

    external fun nativeRequestControlsPanelVisible()

    external fun nativeShowModalPanel()

    external fun nativeHideModalPanel()

    external fun nativeIsModalActive(): Boolean

    external fun nativeSetModalDocked(
        docked: Boolean,
        azimuthDeg: Float,
    )

    external fun nativeSetFullStatsActive(active: Boolean)

    external fun nativeSetUiPanelGeometry(
        radius: Float,
        centralAngleDeg: Float,
    )

    external fun nativeSetByButtonAsBack(enabled: Boolean)

    external fun nativeSetHoverHapticsEnabled(enabled: Boolean)

    external fun nativeRequestFrameCapture(path: String)

    external fun nativeSetDebugCameraOffset(
        yaw: Float,
        pitch: Float,
        x: Float,
        y: Float,
        z: Float,
    )

    external fun nativeTakeLastPlaybackError(): String?

    // Fase 0.3 Seção 8: Fotos 360° e Fotos 3D estéreo (T8.3, T8.4)
    external fun nativeLoadPhoto(
        rgba: ByteArray,
        width: Int,
        height: Int,
        screenMode: Int,
    )

    external fun nativeClearPhoto()

    external fun nativeSetPhotoZoom(zoom: Float)

    external fun nativeSetPhotoPan(
        panX: Float,
        panY: Float,
    )

    fun loadPhoto(
        rgba: ByteArray,
        width: Int,
        height: Int,
        screenMode: Int,
    ) {
        nativeLoadPhoto(rgba, width, height, screenMode)
    }

    fun clearPhoto() {
        nativeClearPhoto()
    }

    fun setPhotoZoom(zoom: Float) {
        nativeSetPhotoZoom(zoom)
    }

    fun setPhotoPan(
        panX: Float,
        panY: Float,
    ) {
        nativeSetPhotoPan(panX, panY)
    }

    /**
     * Exibe o modal de formato de tela no 3º Quad dedicado frontal (VRModalPresentation).
     */
    fun openScreenFormatModal() {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showScreenFormatModal()
        }
    }

    /**
     * Exibe o modal de configurações e estilo do Passthrough no 3º Quad dedicado frontal (VRModalPresentation).
     */
    fun openPassthroughSettingsModal() {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showPassthroughSettingsModal()
        }
    }

    /**
     * Executa a auto-detecção da cor de fundo de chroma key para o vídeo em reprodução.
     * Extrai um frame leve via [android.media.MediaMetadataRetriever] de forma assíncrona e analisa
     * as bordas perimétricas com [com.tucavr.chroma.ChromaColorDetector].
     */
    fun detectCurrentVideoChromaKey(onResult: (com.tucavr.chroma.ChromaDetectionResult?) -> Unit) {
        val source = currentPlaybackSource
        if (source == null) {
            onResult(null)
            return
        }
        val currentSec = lastMediaProgressCurrent
        val timeUs = (currentSec * 1_000_000L).toLong().coerceAtLeast(0L)
        val currentScreenMode = nativeGet3DMode()

        CoroutineScope(Dispatchers.IO).launch {
            var result: com.tucavr.chroma.ChromaDetectionResult? = null
            val retriever = android.media.MediaMetadataRetriever()
            try {
                when (source) {
                    is PlaybackSource.LocalFile -> retriever.setDataSource(source.path)
                    is PlaybackSource.Http -> retriever.setDataSource(source.url, emptyMap())
                    is PlaybackSource.Dlna -> retriever.setDataSource(source.url, emptyMap())
                    else -> {
                        // Protocolos customizados de rede sem endpoint MediaMetadataRetriever nativo
                    }
                }
                val bitmap =
                    retriever.getScaledFrameAtTime(timeUs, android.media.MediaMetadataRetriever.OPTION_CLOSEST, 320, 180)
                        ?: retriever.getScaledFrameAtTime(timeUs, android.media.MediaMetadataRetriever.OPTION_CLOSEST_SYNC, 320, 180)
                        ?: retriever.frameAtTime

                if (bitmap != null) {
                    result = com.tucavr.chroma.ChromaColorDetector.detectFromBitmap(bitmap, currentScreenMode)
                }
            } catch (e: Exception) {
                VRLog.e("VRActivity: Erro na auto-deteccao de chroma", e)
            } finally {
                try {
                    retriever.release()
                } catch (_: Exception) {
                }
            }
            withContext(Dispatchers.Main) {
                onResult(result)
            }
        }
    }

    /**
     * Exibe o modal de seleção de Ambientes Virtuais 3D no 3º Quad dedicado frontal (VRModalPresentation).
     */
    fun openEnvironmentSelectorModal() {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showEnvironmentSelectorModal()
        }
    }

    val ambientAudioManager: AmbientAudioManager by lazy { AmbientAudioManager(this) }

    fun setPassthroughEnabled(
        enabled: Boolean,
        updatePrefs: Boolean = true,
    ) {
        if (updatePrefs) {
            FeatureFlags.setEnabled(this, FeatureFlags.Flag.PASSTHROUGH, enabled)
        }
        nativeSetPassthroughEnabled(enabled)
        runOnUiThread {
            controlsPresentation?.updatePassthroughState(enabled)
        }
    }

    fun setVirtualEnvironment(environmentId: String) {
        environmentStore.setActiveEnvironment(environmentId)
        val requiresPassthrough = PassthroughSyncPolicy.shouldEnablePassthroughForEnvironment(environmentId)
        if (requiresPassthrough) {
            setPassthroughEnabled(true)
            nativeSetEnvironment(PassthroughSyncPolicy.resolveEffectiveEnvironment(environmentId))
            ambientAudioManager.stopAmbient()
        } else {
            if (nativeIsPassthroughSupported()) {
                setPassthroughEnabled(false)
            }
            nativeSetEnvironment(environmentId)

            // Aplica transform customizado se o usuário já tiver ajustado a tela para este ambiente.
            // Se nunca customizou, o C++ já aplica o default de config.ini em LoadEnvironmentMesh.
            val transform = screenTransformStore.get(environmentId)
            if (transform.isCustomized) {
                nativeSetScreenTransform(
                    transform.posX,
                    transform.posY,
                    transform.posZ,
                    transform.scaleX,
                    transform.scaleY,
                )
            }

            val volume = EnvironmentRegistry.get(environmentId)?.ambientVolume ?: 0.0f
            if (volume > 0.0f) {
                ambientAudioManager.playAmbient(environmentId, volume)
            } else {
                ambientAudioManager.stopAmbient()
            }
        }
    }

    fun resetScreenPosition() {
        val currentEnv = environmentStore.getActiveEnvironment()
        screenTransformStore.reset(currentEnv)
        nativeResetScreenPosition()
    }

    /**
     * Fecha o modal frontal flutuante (3º Quad).
     */
    fun dismissModalPanel() {
        runOnUiThread {
            nativeHideModalPanel()
            modalPresentation?.dismissModal()
        }
    }

    fun openBrowserSession() {
        runOnUiThread {
            browserPresentation?.navigateToHome()
            nativeSetBrowserActive(true)
        }
    }

    fun closeBrowserSession() {
        runOnUiThread {
            nativeSetBrowserActive(false)
            browserPresentation?.navigateToHome()
        }
    }

    fun setBrowserGeometryMode(isCurved: Boolean) {
        nativeSetBrowserGeometryMode(isCurved)
    }

    enum class DebugStatsDisplayMode {
        CLOSED,
        COMPACT,
        FULL,
    }

    var debugStatsMode: DebugStatsDisplayMode = DebugStatsDisplayMode.CLOSED
        private set

    val statsTelemetryListeners = mutableListOf<(String) -> Unit>()

    /**
     * Alterna o modo de exibição de estatísticas técnicas no ciclo de 3 estados (#99):
     * CLOSED -> COMPACT -> FULL -> CLOSED.
     */
    fun cycleDebugStatsMode() {
        runOnUiThread {
            when (debugStatsMode) {
                DebugStatsDisplayMode.CLOSED -> {
                    debugStatsMode = DebugStatsDisplayMode.COMPACT
                    nativeSetModalDocked(true, 38.0f)
                    nativeSetFullStatsActive(false)
                    nativeShowModalPanel()
                    modalPresentation?.showCompactDebugStats()
                    presentation?.hideFullDebugStats()
                }
                DebugStatsDisplayMode.COMPACT -> {
                    debugStatsMode = DebugStatsDisplayMode.FULL
                    modalPresentation?.dismissModal()
                    nativeSetModalDocked(false, 0.0f)
                    nativeSetFullStatsActive(true)
                    nativeRequestUiPanelVisible()
                    presentation?.showFullDebugStats()
                }
                DebugStatsDisplayMode.FULL -> {
                    debugStatsMode = DebugStatsDisplayMode.CLOSED
                    presentation?.hideFullDebugStats()
                    nativeSetFullStatsActive(false)
                    modalPresentation?.dismissModal()
                }
            }
        }
    }

    fun onCompactStatsDismissed() {
        if (debugStatsMode == DebugStatsDisplayMode.COMPACT) {
            debugStatsMode = DebugStatsDisplayMode.CLOSED
            nativeSetModalDocked(false, 0.0f)
        }
    }

    fun onFullStatsDismissed() {
        if (debugStatsMode == DebugStatsDisplayMode.FULL) {
            debugStatsMode = DebugStatsDisplayMode.CLOSED
            nativeSetFullStatsActive(false)
        }
    }

    fun onModalDismissedFromNative() {
        if (debugStatsMode == DebugStatsDisplayMode.COMPACT) {
            debugStatsMode = DebugStatsDisplayMode.CLOSED
            nativeSetModalDocked(false, 0.0f)
        }
    }

    /**
     * Exibe o modal de Estatísticas Técnicas no ciclo de 3 estados (ou modal frontal avulso).
     */
    fun openDebugStatsModal() {
        cycleDebugStatsMode()
    }

    /**
     * Aplica uma nova trilha de áudio e atualiza a reprodução imediatamente caso ativa.
     */
    fun switchAudioTrack(ordinal: Int) {
        if (silentPreloadRequest > 0L && silentPreloadRequest == sharedPreloadOpenRequest) return
        val client = sharedClient
        val mediaId = sharedMediaId
        val generation = sharedOpenedGeneration
        if (client != null && sharedPreloadMode && mediaId != null && generation != null) {
            currentAudioTrackOrdinal = ordinal
            val selectedTrack = currentMediaMetadata?.tracks
                ?.filter { it.kind == com.tucavr.filebrowser.TrackKind.AUDIO }
                ?.firstOrNull { it.ordinal == ordinal }
            val liveId = liveQuestId
            if (liveId != null) stopLiveQuest(client, liveId, "audio_track_change")
            syncScope.launch {
                val res = runCatching {
                    withContext(Dispatchers.IO) {
                        val st = client.session()
                        client.selectAudioTrack(mediaId, generation, st.revision, ordinal)
                    }
                }
                res.onSuccess {
                    val codec = selectedTrack?.codec?.lowercase().orEmpty()
                    val msg = if (codec.isNotEmpty() && codec != "ac3" && codec != "ac-3") {
                        "Switched track (Denon 5.1 needs AC-3 5.1; use Streaming for $codec)"
                    } else {
                        "Soundtrack switched — press Play to resume"
                    }
                    Toast.makeText(this@VRActivity, msg, Toast.LENGTH_LONG).show()
                }.onFailure { err ->
                    Toast.makeText(this@VRActivity, "Track switch failed: ${err.message}", Toast.LENGTH_SHORT).show()
                }
            }
            return
        }
        currentAudioTrackOrdinal = ordinal
        nativeSetAudioTrack(ordinal)
        if (currentPlaybackSource != null && lastMediaProgressCurrent > 0f) {
            nativeSeekVideo(lastMediaProgressCurrent)
        }
    }

    /**
     * Exibe o modal de Legendas no 3º Quad dedicado frontal (VRModalPresentation).
     */
    fun openSubtitlesModal() {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showSubtitlesModal()
        }
    }

    /**
     * Exibe o modal de Trilhas de Áudio no 3º Quad dedicado frontal (VRModalPresentation).
     */
    fun openAudioTracksModal() {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showAudioTracksModal()
        }
    }

    /**
     * Exibe o prompt de confirmação de retomada ("Retomar de XX:XX?") no 3º Quad frontal (VRModalPresentation).
     */
    fun openResumePromptModal(
        entry: com.tucavr.history.PlaybackHistory,
        onResume: () -> Unit,
        onRestart: () -> Unit,
    ) {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showResumePromptModal(entry, onResume, onRestart)
        }
    }

    /**
     * Exibe o modal de confirmação de exclusão no 3º Quad frontal (VRModalPresentation).
     */
    fun openConfirmDeleteModal(
        title: String,
        message: String,
        confirmText: String = getString(R.string.network_delete_server_confirm),
        cancelText: String = getString(R.string.network_delete_server_cancel),
        onConfirm: () -> Unit,
    ) {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showConfirmDeleteModal(
                title = title,
                message = message,
                confirmText = confirmText,
                cancelText = cancelText,
                onConfirm = onConfirm,
            )
        }
    }

    /**
     * Exibe o modal de fila de reprodução / playlist no 3º Quad frontal (VRModalPresentation).
     */
    fun openPlaylistModal() {
        runOnUiThread {
            nativeShowModalPanel()
            modalPresentation?.showPlaylistModal(playlistQueueManager) { index ->
                playlistQueueManager.skipTo(index)
            }
        }
    }

    /**
     * Inicia a reprodução sequencial de uma playlist.
     */
    fun startPlaylist(
        playlist: Playlist,
        items: List<PlaylistItem>,
        startIndex: Int = 0,
    ) {
        playlistQueueManager.startPlaylist(playlist, items, startIndex)
    }

    /**
     * Toca um item da playlist na sessão OpenXR / Rust.
     */
    fun playPlaylistItem(item: PlaylistItem) {
        CoroutineScope(Dispatchers.Main).launch {
            val smbStore = SmbCredentialStore(this@VRActivity)
            val ftpStore = FtpCredentialStore(this@VRActivity)
            val sftpStore = SftpCredentialStore(this@VRActivity)
            val savedServerDao = AppDatabase.getInstance(this@VRActivity).savedServerDao()
            val source =
                withContext(Dispatchers.IO) {
                    item.toPlaybackSource(smbStore, ftpStore, sftpStore, savedServerDao)
                }
            if (source == null) {
                // Item indisponível (servidor offline / desconhecido). Pular para o próximo sem crashar.
                runOnUiThread {
                    Toast.makeText(this@VRActivity, getString(R.string.playlists_item_unavailable, item.title), Toast.LENGTH_SHORT).show()
                    playlistQueueManager.playNext()
                }
                return@launch
            }

            when (source) {
                is PlaybackSource.LocalFile -> playFile(source.path, source.sizeBytes)
                is PlaybackSource.Http -> playUrl(source.url)
                is PlaybackSource.Smb -> playSmb(source.server, source.path, source.sizeBytes)
                is PlaybackSource.Nfs -> playNfs(source.server, source.path, source.sizeBytes)
                is PlaybackSource.Dlna -> playDlna(source.server, source.title, source.url, source.sizeBytes)
                is PlaybackSource.Ftp -> playFtp(source.server, source.path, source.sizeBytes)
                is PlaybackSource.Sftp -> playSftp(source.server, source.path, source.sizeBytes)
                is PlaybackSource.Webdav -> playWebdav(source.server, source.path, source.sizeBytes)
            }
        }
    }

    fun getBatteryPercent(): Int {
        val intent = registerReceiver(null, android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED))
        val level = intent?.getIntExtra(android.os.BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(android.os.BatteryManager.EXTRA_SCALE, -1) ?: -1
        return if (level >= 0 && scale > 0) (level * 100) / scale else 100
    }

    fun isBatteryCharging(): Boolean {
        val intent = registerReceiver(null, android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED))
        val status = intent?.getIntExtra(android.os.BatteryManager.EXTRA_STATUS, -1) ?: -1
        return status == android.os.BatteryManager.BATTERY_STATUS_CHARGING || status == android.os.BatteryManager.BATTERY_STATUS_FULL
    }

    // T6.4: playback SMB (credenciais como parametros separados, ver playSmb()).
    external fun nativePlaySmb(
        host: String,
        port: Int,
        share: String,
        path: String,
        username: String,
        password: String,
        domain: String,
        startTimeSec: Float,
    )

    // T6.1/T6.4: listagem SMB (bloqueante — SEMPRE chamar de uma coroutine em
    // Dispatchers.IO, nunca da UI thread). Retorno: linhas separadas por \n,
    // ou "ERROR:<mensagem>" (ver rust/bridge/src/lib.rs).
    external fun nativeSmbListShares(
        host: String,
        port: Int,
        username: String,
        password: String,
        domain: String,
    ): String

    external fun nativeSmbListDirectory(
        host: String,
        port: Int,
        username: String,
        password: String,
        domain: String,
        share: String,
        path: String,
    ): String

    // Poda de pastas vazias (rede): varredura recursiva "esta pasta tem alguma midia
    // reproduzivel?" (ver rust/protocols/src/folder_scan.rs) -- UMA conexao pra toda a
    // subarvore, sem limite de profundidade fixo, com deadline de seguranca de 10s.
    // Chamada BLOQUEANTE (pode levar ate o deadline inteiro) -- SEMPRE de Dispatchers.IO.
    // Retorno: "{0|1}\t{0|1}" (has_media\tcompleted_fully) ou "ERROR:<mensagem>".
    external fun nativeSmbScanFolderHasMedia(
        host: String,
        port: Int,
        username: String,
        password: String,
        domain: String,
        share: String,
        path: String,
    ): String

    // T7.1: probe HEAD-based de URL HTTP(S) (bloqueante, mesma ressalva acima).
    // Retorno: "OK\t{seekable 0|1}\t{content_length ou -1}" ou "ERROR:<mensagem>".
    external fun nativeProbeHttpUrl(url: String): String

    // T6.4: playback FTP (credenciais como parametros separados, ver playFtp()).
    external fun nativePlayFtp(
        host: String,
        port: Int,
        path: String,
        username: String,
        password: String,
        startTimeSec: Float,
    )

    // T6.1/T6.4: listagem FTP (bloqueante — SEMPRE de Dispatchers.IO).
    // Retorno: linhas separadas por \n, ou "ERROR:<mensagem>".
    external fun nativeFtpListDirectory(
        host: String,
        port: Int,
        username: String,
        password: String,
        path: String,
    ): String

    // Poda de pastas vazias (rede) — ver comentario em nativeSmbScanFolderHasMedia.
    external fun nativeFtpScanFolderHasMedia(
        host: String,
        port: Int,
        username: String,
        password: String,
        path: String,
    ): String

    // T6.4: playback SFTP. `privateKey`: conteudo PEM da chave privada (nao
    // um caminho de arquivo, ver rust/protocols/src/sftp/uri.rs), string
    // vazia = autenticacao por senha.
    external fun nativePlaySftp(
        host: String,
        port: Int,
        path: String,
        username: String,
        password: String,
        privateKey: String,
        expectedFingerprint: String,
        startTimeSec: Float,
    )

    // T6.2/T6.4: listagem SFTP (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeSftpListDirectory(
        host: String,
        port: Int,
        username: String,
        password: String,
        privateKey: String,
        expectedFingerprint: String,
        path: String,
    ): String

    // Poda de pastas vazias (rede) — ver comentario em nativeSmbScanFolderHasMedia.
    external fun nativeSftpScanFolderHasMedia(
        host: String,
        port: Int,
        username: String,
        password: String,
        privateKey: String,
        expectedFingerprint: String,
        path: String,
    ): String

    // T6.2 / #57: Consulta host key SFTP para confirmacao TOFU sem autenticar.
    external fun nativeSftpProbeHostKey(
        host: String,
        port: Int,
    ): String

    // Drops the pooled SMB/SFTP sessions of a removed server (does not block).
    external fun nativeSmbClosePooledSessions(
        host: String,
        port: Int,
    )

    external fun nativeSftpClosePooledSessions(
        host: String,
        port: Int,
    )

    // T5.1/T5.4: playback NFS
    external fun nativePlayNfs(
        host: String,
        port: Int,
        exportPath: String,
        filePath: String,
        version: Int,
        startTimeSec: Float,
    )

    // T5.2/T5.4: listagem de diretório NFS (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeNfsListDirectory(
        host: String,
        port: Int,
        exportPath: String,
        dirPath: String,
        version: Int,
    ): String

    // Poda de pastas vazias (rede) — ver comentario em nativeSmbScanFolderHasMedia.
    external fun nativeNfsScanFolderHasMedia(
        host: String,
        port: Int,
        exportPath: String,
        dirPath: String,
        version: Int,
    ): String

    // T5.2/T5.4: listagem de exports NFS (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeNfsListExports(
        host: String,
        port: Int,
    ): String

    // T3.1/T3.2: playback WebDAV
    external fun nativePlayWebdav(
        host: String,
        port: Int,
        basePath: String,
        filePath: String,
        username: String,
        password: String,
        useHttps: Boolean,
        acceptInvalidCerts: Boolean,
        startTimeSec: Float,
    )

    // T3.1: listagem de diretório WebDAV (bloqueante — SEMPRE de Dispatchers.IO)
    external fun nativeWebdavListDirectory(
        host: String,
        port: Int,
        basePath: String,
        dirPath: String,
        username: String,
        password: String,
        useHttps: Boolean,
        acceptInvalidCerts: Boolean,
    ): String

    // Poda de pastas vazias (rede) — ver comentario em nativeSmbScanFolderHasMedia.
    external fun nativeWebdavScanFolderHasMedia(
        host: String,
        port: Int,
        basePath: String,
        dirPath: String,
        username: String,
        password: String,
        useHttps: Boolean,
        acceptInvalidCerts: Boolean,
    ): String

    // T10.1: Varredura de servidores na rede local (bloqueante — SEMPRE de Dispatchers.IO).
    // Retorno: linhas separadas por \n, cada uma com "PROTOCOL\tNAME\tHOST\tPORT\tPATH"
    external fun nativeDiscoveryScan(timeoutMs: Int): String

    // T7.2: Device Description UPnP/DLNA (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeDlnaGetDevice(location: String): String

    // T7.3: Browse ContentDirectory UPnP/DLNA (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeDlnaBrowse(
        controlUrl: String,
        objectId: String,
        startIndex: Int,
        maxCount: Int,
    ): String

    // T8.1/T8.6: Probe de variantes HLS (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeHlsProbeVariants(url: String): String

    // T2.1/T2.6: Probe de representações DASH (bloqueante — SEMPRE de Dispatchers.IO).
    external fun nativeDashProbeRepresentations(url: String): String

    // Network thumbnails: open the remote file once (handle, 0 on failure), then read the metadata
    // wire string and decode one RGBA frame from that same session. Blocking, Dispatchers.IO only.
    // The handle must always be released with nativeThumbnailSessionClose (decode also consumes it).
    external fun nativeSmbThumbnailOpen(
        host: String,
        port: Int,
        username: String,
        password: String,
        domain: String,
        share: String,
        path: String,
        cancelToken: Long,
    ): Long

    external fun nativeFtpThumbnailOpen(
        host: String,
        port: Int,
        username: String,
        password: String,
        path: String,
        cancelToken: Long,
    ): Long

    external fun nativeSftpThumbnailOpen(
        host: String,
        port: Int,
        username: String,
        password: String,
        privateKey: String,
        expectedFingerprint: String,
        path: String,
        cancelToken: Long,
    ): Long

    external fun nativeNfsThumbnailOpen(
        host: String,
        port: Int,
        exportPath: String,
        filePath: String,
        version: Int,
        cancelToken: Long,
    ): Long

    external fun nativeWebdavThumbnailOpen(
        host: String,
        port: Int,
        basePath: String,
        filePath: String,
        username: String,
        password: String,
        useHttps: Boolean,
        acceptInvalidCerts: Boolean,
        cancelToken: Long,
    ): Long

    external fun nativeThumbnailSessionMetadata(handle: Long): String

    external fun nativeThumbnailSessionDecode(
        handle: Long,
        maxWidth: Int,
        maxHeight: Int,
    ): ByteArray?

    external fun nativeThumbnailSessionClose(handle: Long)

    // Cancela a geração de um thumbnail em andamento associada ao cancelToken
    external fun nativeCancelThumbnailGeneration(cancelToken: Long)

    // Preview de arrasto no seekbar (T-seek-ux): mesma logica das duas
    // funcoes acima, so que devolve N frames concatenados (um a cada
    // intervalSeconds) em vez de 1 — ver core::thumbnail::generate_strip.
    // Retorno: RGBA cru, byteArray.size / (maxWidth*maxHeight*4) frames na
    // ordem do arquivo (posicao do frame i = (i+1)*intervalSeconds), ou
    // null em qualquer falha. So SMB/SFTP tem geracao de thumbnail hoje.
    external fun nativeSmbGenerateThumbnailStrip(
        host: String,
        port: Int,
        username: String,
        password: String,
        domain: String,
        share: String,
        path: String,
        intervalSeconds: Float,
        maxWidth: Int,
        maxHeight: Int,
    ): ByteArray?

    external fun nativeSftpGenerateThumbnailStrip(
        host: String,
        port: Int,
        username: String,
        password: String,
        privateKey: String,
        expectedFingerprint: String,
        path: String,
        intervalSeconds: Float,
        maxWidth: Int,
        maxHeight: Int,
    ): ByteArray?

    // Interrompe uma geracao de tira em andamento (as duas funcoes acima sao
    // bloqueantes/sincronas do lado Rust — cancelar a Job do Kotlin nao as
    // interrompe). Ver VRControlsPresentation.stopScrubPreview().
    external fun nativeCancelScrubStrip()

    // Preview de arrasto renderizado direto sobre o quad do video (T-seek-ux)
    // em modos planos (2D/SBS/OU) — ver VRControlsPresentation.updateScrubPreview.
    // Nao coberto: 360/180 (esfera, sem quad pra sobrepor); nesses modos o
    // painel pequeno de sempre (scrubPreview ImageView) continua sendo usado.
    external fun nativeUpdateScrubOverlay(
        rgba: ByteArray,
        width: Int,
        height: Int,
    )

    external fun nativeSetScrubOverlayVisible(visible: Boolean)

    // Bug de auto-hide durante digitacao (ver showNativeKeyboardFor/
    // hideNativeKeyboard abaixo, e KEYBOARD_ACTIVE em rust/bridge/src/lib.rs):
    // avisa o render loop C++ pra suprimir o fade-out do painel enquanto o
    // teclado nativo estiver aberto.
    external fun nativeSetKeyboardActive(active: Boolean)

    // Fase 0.4 T5: Foveated Rendering. So tem efeito real no caminho Vulkan
    // (padrao de build); GLES aceita a chamada mas nao aplica — ver
    // comentario em native/src/vr_player_app.cpp. Chamada barata (so um
    // atomic no lado Rust), segura direto da UI thread.
    external fun nativeSetFoveationEnabled(enabled: Boolean)

    external fun nativeSetFoveationMode(mode: Int)

    external fun nativeGetFoveationMode(): Int

    external fun nativeSetPauseOnExit(enabled: Boolean)

    // Modo Ambiente: halo de luz atrás da tela, derivado da cor do
    // frame. Vulkan-only, GLES aceita a chamada mas não aplica. Só tem efeito visual
    // com ambiente Void ativo, fora de modos esfera e sem Passthrough ligado.
    external fun nativeSetAmbientMode(enabled: Boolean)

    // RF-ENV-007: Ajuste de Iluminação e Cor do Ambiente (Fase 0.5 §4)
    external fun nativeSetEnvironmentBrightness(brightness: Float)

    external fun nativeSetScreenGlowIntensity(intensity: Float)

    external fun nativeSetColorTemperature(kelvin: Float)

    external fun nativeSetNightMode(enabled: Boolean)

    // Fase 0.3 Seção 5: Hand Tracking / Gestos (XR_EXT_hand_tracking).
    external fun nativeSetHandTrackingEnabled(enabled: Boolean)

    external fun nativeGetHandTrackingEnabled(): Boolean

    // Fase 0.3 Seção 2: Passthrough / Mixed Reality (Vulkan-only, XR_FB_passthrough).
    external fun nativeSetPassthroughEnabled(enabled: Boolean)

    external fun nativeIsPassthroughSupported(): Boolean

    external fun nativeSetPassthroughStyle(
        opacity: Float,
        edgeRendering: Boolean,
    )

    external fun nativeGetPassthroughOpacity(): Float

    external fun nativeGetPassthroughEdgeRendering(): Boolean

    // Chroma Key e Packed Alpha: recorte de fundo para Passthrough
    external fun nativeSetChromaKeyEnabled(enabled: Boolean)

    external fun nativeGetChromaKeyEnabled(): Boolean

    external fun nativeSetChromaKeyMode(mode: Int)

    external fun nativeGetChromaKeyMode(): Int

    external fun nativeSetChromaKeyColor(color: Int)

    external fun nativeGetChromaKeyColor(): Int

    external fun nativeSetChromaKeySimilarity(similarity: Float)

    external fun nativeGetChromaKeySimilarity(): Float

    external fun nativeSetChromaKeySmoothness(smoothness: Float)

    external fun nativeGetChromaKeySmoothness(): Float

    external fun nativeResetScreenPosition()

    external fun nativeSetScreenTransform(
        posX: Float,
        posY: Float,
        posZ: Float,
        scaleX: Float,
        scaleY: Float,
    )

    external fun nativeSetEnvironment(environmentId: String)

    // T13.1: metadados de midia (container/duracao/bitrate/trilhas) pra tela
    // de detalhe do arquivo — bloqueante (probe de container, rede se remoto),
    // SEMPRE de Dispatchers.IO. Retorno: string na gramatica de
    // rust/media-logic/src/metadata_wire.rs, ou "ERROR:<mensagem>" (ver
    // MediaMetadataReader.parse).
    external fun nativeReadMediaMetadata(path: String): String

    external fun nativeSmbReadMetadata(
        host: String,
        port: Int,
        username: String,
        password: String,
        domain: String,
        share: String,
        path: String,
    ): String

    external fun nativeFtpReadMetadata(
        host: String,
        port: Int,
        username: String,
        password: String,
        path: String,
    ): String

    external fun nativeSftpReadMetadata(
        host: String,
        port: Int,
        username: String,
        password: String,
        privateKey: String,
        expectedFingerprint: String,
        path: String,
    ): String

    external fun nativeNfsReadMetadata(
        host: String,
        port: Int,
        exportPath: String,
        filePath: String,
        version: Int,
    ): String

    external fun nativeWebdavReadMetadata(
        host: String,
        port: Int,
        basePath: String,
        filePath: String,
        username: String,
        password: String,
        useHttps: Boolean,
        acceptInvalidCerts: Boolean,
    ): String

    // T13.2: seleciona a trilha de audio pro PROXIMO load — so tem efeito
    // combinada com um play logo em seguida (ver nota em rust/bridge/src/lib.rs
    // sobre select_audio_track). Chamada barata (so grava um campo), segura
    // direto da UI thread.
    external fun nativeSetAudioTrack(ordinal: Int)

    external fun nativeSetSpatialAudioMode(mode: Int)

    external fun nativeSetSpatialAudioHeadTracking(enabled: Boolean)

    // T4.4: Modo screen-locked — speakers fixos relativos à tela em vez do espaço absoluto.
    external fun nativeSetAudioScreenLocked(locked: Boolean)

    // Legendas (SRT / WebVTT — Fase 0.2 T9.1-T9.6)
    external fun nativeSetSubtitleTrack(trackIndex: Int)

    external fun nativeGetSubtitleTrack(): Int

    external fun nativeSetSubtitleOffsetMs(offsetMs: Long)

    external fun nativeGetSubtitleOffsetMs(): Long

    external fun nativeLoadExternalSubtitle(path: String): Boolean

    external fun nativeGetSubtitleTrackCount(): Int

    external fun nativeGetSubtitleTrackInfoWire(): String?

    // T7.6: idioma do sistema para auto-selecao de faixa embutida.
    external fun nativeSetPreferredSubtitleLanguage(lang: String)

    // T14.1/T14.2: Notifica o pipeline de render nativo (C++/Rust) sobre o nível térmico atual
    external fun nativeSetThermalLevel(level: Int)

    // "Buffer estilo YouTube" (ver media_logic::buffer_gate no lado Rust):
    // RAM total do aparelho, chamado uma vez no startup — escala o teto do
    // buffer profundo pausado pelo dispositivo real em vez de um número
    // fixo cravado pro Quest 3.
    external fun nativeSetDeviceTotalMemoryBytes(bytes: Long)

    // Painel de Estatísticas Técnicas / Stats for Nerds (ver docs/DEBUGGING.md)
    external fun nativeSetDebugStatsEnabled(enabled: Boolean)

    // N1: Propaga o identificador de sessão ativo para C++ e Rust
    external fun nativeSetSessionId(sessionId: String)

    external fun nativeSetBrowserGeometryMode(isCurved: Boolean)

    external fun nativeSetBrowserActive(active: Boolean)

    // Upscaling de vídeo (Vulkan MQSR / SGSR1): 0=OFF, 1=QUALITY, 2=PERFORMANCE, 3=AUTO
    external fun nativeSetUpscalingMode(mode: Int)
}
