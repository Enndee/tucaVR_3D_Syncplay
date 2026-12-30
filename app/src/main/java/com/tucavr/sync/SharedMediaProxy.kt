package com.tucavr.sync

import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.HttpURLConnection
import java.net.URL
import java.security.SecureRandom
import java.util.concurrent.Executors

/** In-process loopback bridge for FFmpeg HTTP. Bearer never appears in the playback URL. */
internal class SharedMediaProxy(private val client: SharedServerClient, private val mediaId: String) : AutoCloseable {
    private val server = ServerSocket(0, 32, InetAddress.getByName("127.0.0.1"))
    private val workers = Executors.newFixedThreadPool(12)
    private val secret = ByteArray(24).also { SecureRandom().nextBytes(it) }.joinToString("") { "%02x".format(it) }
    val url = "http://127.0.0.1:${server.localPort}/$secret"

    init {
        Thread({
            while (!server.isClosed) {
                try { val socket = server.accept(); workers.execute { serve(socket) } } catch (_: Exception) { break }
            }
        }, "shared-media-accept").apply { isDaemon = true; start() }
    }

    private fun serve(socket: Socket) {
        socket.use { local ->
            local.soTimeout = 15000
            local.tcpNoDelay = true
            try {
                val input = local.getInputStream().bufferedReader(Charsets.ISO_8859_1)
                val request = input.readLine() ?: return
                if (request.length > 4096) return
                val parts = request.split(' ')
                if (parts.size != 3 || parts[1] != "/$secret" || parts[0] !in listOf("GET", "HEAD")) return
                var range: String? = null
                var count = 0
                while (true) {
                    val line = input.readLine() ?: return
                    count += line.length
                    if (count > 8192) return
                    if (line.isEmpty()) break
                    if (line.startsWith("Range:", true)) {
                        val value = line.substringAfter(':').trim()
                        if (!Regex("bytes=[0-9]*-[0-9]*").matches(value) || value == "bytes=-") return
                        range = value
                    }
                }
                val upstream = URL(client.mediaUrl(mediaId)).openConnection() as HttpURLConnection
                try {
                    upstream.instanceFollowRedirects = false
                    upstream.connectTimeout = 5000
                    upstream.readTimeout = 20000
                    upstream.requestMethod = parts[0]
                    upstream.setRequestProperty("Authorization", client.authorizationHeader())
                    if (range != null) upstream.setRequestProperty("Range", range)
                    val status = upstream.responseCode
                    val out = local.getOutputStream()
                    val reason = when (status) { 200 -> "OK"; 206 -> "Partial Content"; 416 -> "Range Not Satisfiable"; else -> "Error" }
                    val header = StringBuilder("HTTP/1.1 $status $reason\r\nConnection: close\r\n")
                    for (name in listOf("Content-Length", "Content-Range", "Accept-Ranges", "Content-Type")) {
                        upstream.getHeaderField(name)?.takeIf { !it.contains('\r') && !it.contains('\n') }?.let { header.append("$name: $it\r\n") }
                    }
                    header.append("\r\n")
                    out.write(header.toString().toByteArray(Charsets.ISO_8859_1))
                    if (parts[0] == "GET" && status in 200..299) {
                        upstream.inputStream.use { stream ->
                            val buffer = ByteArray(64 * 1024)
                            while (true) {
                                val read = stream.read(buffer)
                                if (read < 0) break
                                out.write(buffer, 0, read)
                            }
                        }
                    }
                    out.flush()
                } finally { upstream.disconnect() }
            } catch (_: Exception) { /* Aborted seek/close or transport error. */ }
        }
    }

    override fun close() { server.close(); workers.shutdownNow() }
}