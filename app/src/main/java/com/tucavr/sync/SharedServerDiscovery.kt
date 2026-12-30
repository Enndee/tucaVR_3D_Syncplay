package com.tucavr.sync

import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.NetworkInterface
import java.net.SocketTimeoutException
import org.json.JSONObject

/** Unauthenticated LAN hints only; selection never pairs or enables HTTP. */
object SharedServerDiscovery {
    const val PORT = 38773
    const val REQUEST = "3DSYNC_DISCOVER_V1"
    private const val MAX_PACKET = 1024

    fun parseResponse(bytes: ByteArray, sender: InetAddress): String? {
        if (bytes.size > MAX_PACKET || sender !is Inet4Address || sender.isAnyLocalAddress ||
            sender.isLoopbackAddress || sender.isMulticastAddress) return null
        return try {
            val json = JSONObject(String(bytes, Charsets.UTF_8))
            val version = json.opt("version")
            val port = json.opt("port")
            if (json.optString("service") != "3dsync" || version !is Int || version != 1 ||
                port !is Int || port !in 1..65535) null
            else "http://${sender.hostAddress}:$port"
        } catch (_: Exception) { null }
    }

    private fun broadcastTargets(): List<InetAddress> {
        val targets = linkedSetOf<InetAddress>()
        runCatching { targets.add(InetAddress.getByName("255.255.255.255")) }
        runCatching {
            val ifaces = NetworkInterface.getNetworkInterfaces()
            while (ifaces != null && ifaces.hasMoreElements()) {
                val iface = ifaces.nextElement()
                if (!iface.isUp || iface.isLoopback) continue
                for (addr in iface.interfaceAddresses) {
                    val bcast = addr.broadcast
                    if (bcast is Inet4Address) targets.add(bcast)
                }
            }
        }
        return targets.toList()
    }

    fun scan(timeoutMs: Int = 2500): List<String> {
        require(timeoutMs > 0)
        val found = linkedSetOf<String>()
        DatagramSocket().use { socket ->
            socket.broadcast = true
            val request = REQUEST.toByteArray(Charsets.US_ASCII)
            val targets = broadcastTargets()
            fun sendBurst() {
                for (target in targets) {
                    runCatching { socket.send(DatagramPacket(request, request.size, target, PORT)) }
                }
            }
            sendBurst()
            val retryAt = System.nanoTime() + 300_000_000L
            var retried = false
            val deadline = System.nanoTime() + timeoutMs * 1_000_000L
            while (found.size < 50) {
                val now = System.nanoTime()
                val remaining = (deadline - now) / 1_000_000L
                if (remaining <= 0) break
                val waitMs = if (!retried && found.isEmpty() && now < retryAt) {
                    ((retryAt - now) / 1_000_000L).coerceIn(1L, remaining)
                } else {
                    if (!retried && found.isEmpty()) {
                        sendBurst()
                        retried = true
                    }
                    remaining
                }
                socket.soTimeout = waitMs.coerceAtMost(Int.MAX_VALUE.toLong()).toInt().coerceAtLeast(1)
                val buffer = ByteArray(MAX_PACKET + 1)
                val packet = DatagramPacket(buffer, buffer.size)
                try {
                    socket.receive(packet)
                } catch (_: SocketTimeoutException) {
                    if (!retried && found.isEmpty() && System.nanoTime() < deadline) {
                        sendBurst()
                        retried = true
                        continue
                    }
                    break
                }
                parseResponse(packet.data.copyOfRange(packet.offset, packet.offset + packet.length), packet.address)?.let { found.add(it) }
            }
        }
        return found.toList()
    }
}