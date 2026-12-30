package com.tucavr.sync

import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.net.HttpURLConnection
import java.net.URL

/** Activity-owned, opt-in poller. It never opens media or posts server controls. */
internal class SyncClient(
    private val scope: CoroutineScope,
    private val apply: (SyncProtocol.Target, Boolean) -> Int,
) {
    private var job: Job? = null
    private var generation = 0

    fun stop() {
        generation++
        job?.cancel()
        job = null
    }

    fun start(base: String) {
        stop()
        val token = generation
        job = scope.launch(Dispatchers.Main) {
            var lastSeekMs = 0L
            var lastTarget = SyncProtocol.Target("$base/media", 0.0, false, false)
            var lastValidMs = SystemClock.elapsedRealtime()
            while (isActive) {
                val target = withContext(Dispatchers.IO) { fetch(base) }
                if (token != generation || !isActive) break
                if (target != null) {
                    val now = SystemClock.elapsedRealtime()
                    lastTarget = target
                    lastValidMs = now
                    val allowSeek = target.seekAllowed && (lastSeekMs == 0L || now - lastSeekMs >= 5000L)
                    when (apply(target, allowSeek)) {
                        2 -> lastSeekMs = now
                        -1 -> Log.w("TucaSync", "No matching active /media session; waiting for user selection")
                    }
                } else if (SystemClock.elapsedRealtime() - lastValidMs > 3000L) {
                    apply(lastTarget.copy(playing = false), false)
                }
                delay(1000)
            }
        }
    }

    private fun fetch(base: String): SyncProtocol.Target? {
        val started = SystemClock.elapsedRealtime()
        var connection: HttpURLConnection? = null
        return try {
            connection = URL("$base/state").openConnection() as HttpURLConnection
            connection.connectTimeout = 1500
            connection.readTimeout = 1500
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            if (connection.responseCode != 200) return null
            val body = connection.inputStream.bufferedReader(Charsets.UTF_8).use { reader ->
                val chars = CharArray(8193)
                val out = StringBuilder()
                while (out.length < chars.size) {
                    val count = reader.read(chars, 0, chars.size - out.length)
                    if (count < 0) break
                    out.append(chars, 0, count)
                }
                out.toString()
            }
            if (body.length > 8192) return null
            SyncProtocol.parse(base, body, (SystemClock.elapsedRealtime() - started) / 1000.0)
        } catch (e: CancellationException) {
            throw e
        } catch (_: Exception) {
            null
        } finally {
            connection?.disconnect()
        }
    }
}