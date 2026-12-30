package com.tucavr.sync

import org.junit.Assert.*
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketTimeoutException
import java.nio.file.Files
import java.security.MessageDigest
import java.util.concurrent.CancellationException
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicReference

class SharedPreloadCacheTest {
    private val bytes = "the correct film".toByteArray()
    private val hash = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
    private val identity = SharedServerClient.Identity("id", "same-name.mp4", bytes.size.toLong(), hash)

    @Test fun verifiesContentNotNameOrLengthAlone() {
        val dir = Files.createTempDirectory("preload-test").toFile()
        try {
            val cache = SharedPreloadCache(dir)
            assertTrue(cache.verify(ByteArrayInputStream(bytes), identity) { true })
            assertFalse(cache.verify(ByteArrayInputStream("the incorrect!!".toByteArray()), identity) { true })
            assertFalse(cache.verify(ByteArrayInputStream(bytes.copyOf(bytes.size - 1)), identity) { true })
            assertFalse(cache.verify(ByteArrayInputStream(bytes + 1), identity) { true })
            assertThrows(CancellationException::class.java) { cache.verify(ByteArrayInputStream(bytes), identity) { false } }
        } finally { dir.deleteRecursively() }
    }

    @Test fun deleteCannotEscapeCacheOrDeletePartial() {
        val dir = Files.createTempDirectory("preload-test").toFile()
        val outside = Files.createTempFile("outside", ".media").toFile()
        try {
            val cache = SharedPreloadCache(dir)
            val partial = dir.resolve("preload-test.partial").apply { writeText("partial") }
            assertFalse(cache.delete(outside))
            assertFalse(cache.delete(partial))
            assertTrue(outside.exists())
            assertTrue(partial.exists())
        } finally { dir.deleteRecursively(); outside.delete() }
    }

    @Test fun pinBeforeVerificationBlocksDeleteAcrossCacheInstances() {
        val dir = Files.createTempDirectory("preload-pin").toFile()
        try {
            val writer = SharedPreloadCache(dir)
            val other = SharedPreloadCache(dir)
            val file = writer.pin(identity)
            file.writeBytes(bytes)
            assertFalse(other.delete(file))
            assertTrue(file.exists())
            assertTrue(writer.verify(file.inputStream(), identity) { true })
            assertFalse(other.delete(file))
        } finally { dir.deleteRecursively() }
    }

    @Test fun unpinnedCacheFileCanBeDeleted() {
        val dir = Files.createTempDirectory("preload-delete").toFile()
        try {
            val file = dir.resolve("${hash}-${bytes.size}.media").apply { writeBytes(bytes) }
            assertTrue(SharedPreloadCache(dir).delete(file))
        } finally { dir.deleteRecursively() }
    }

    @Test fun corruptExistingEntryStopsBeforeDownloadAndRemainsPinned() {
        val dir = Files.createTempDirectory("preload-corrupt").toFile()
        try {
            val cache = SharedPreloadCache(dir)
            val file = cache.pin(identity)
            assertFalse(cache.verifiedExisting(file, identity) { true })
            file.writeText("corrupt")
            val error = assertThrows(CorruptPreloadEntryException::class.java) {
                cache.verifiedExisting(file, identity) { true }
            }
            assertTrue(error.message!!.contains("delete"))
            assertFalse(SharedPreloadCache(dir).delete(file))
            assertEquals("corrupt", file.readText())
        } finally { dir.deleteRecursively() }
    }

    @Test fun spacePreflightRequiresTheWholeFileAndRejectsInvalidSizes() {
        assertTrue(SharedPreloadCache.hasEnoughSpace(identity.size, identity.size))
        assertFalse(SharedPreloadCache.hasEnoughSpace(identity.size, identity.size - 1))
        assertFalse(SharedPreloadCache.hasEnoughSpace(-1, Long.MAX_VALUE))
        assertFalse(SharedPreloadCache.hasEnoughSpace(identity.size, -1))
    }

    @Test fun insufficientSpaceStopsBeforePinPartialOrMediaRequest() {
        val dir = Files.createTempDirectory("preload-space").toFile()
        val requests = CopyOnWriteArrayList<String>()
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val serverFailure = AtomicReference<Throwable?>()
        fun reply(socket: Socket, status: String, body: String) {
            socket.use {
                it.soTimeout = 1000
                val input = it.getInputStream().bufferedReader(Charsets.US_ASCII)
                val path = input.readLine()?.split(' ')?.getOrNull(1)
                    ?: throw IllegalStateException("Malformed test HTTP request")
                requests.add(path)
                while (input.readLine()?.isNotEmpty() == true) { }
                val response = body.toByteArray(Charsets.UTF_8)
                val headers = "HTTP/1.1 $status\r\nContent-Type: application/json\r\n" +
                    "Content-Length: ${response.size}\r\nConnection: close\r\n\r\n"
                it.getOutputStream().apply {
                    write(headers.toByteArray(Charsets.US_ASCII))
                    write(response)
                    flush()
                }
            }
        }
        val serverThread = Thread {
            try {
                reply(server.accept(), "200 OK", """{"token":"test-token"}""")
                server.soTimeout = 250
                try {
                    reply(server.accept(), "404 Not Found", "{}")
                } catch (_: SocketTimeoutException) { }
            } catch (failure: Throwable) {
                serverFailure.set(failure)
            }
        }.apply { isDaemon = true; start() }
        try {
            val spaceIdentity = identity.copy(mediaId = "space-check", sha256 = "f".repeat(64))
            val cache = SharedPreloadCache(dir) { 0L }
            val client = SharedServerClient.join(
                "http://127.0.0.1:${server.localPort}",
                "preload-space-test",
                allowInsecureHttp = true,
            )

            val error = assertThrows(InsufficientPreloadSpaceException::class.java) {
                cache.download(client, spaceIdentity, { true }, { _, _ -> })
            }

            serverThread.join(1500)
            assertFalse("test server did not finish", serverThread.isAlive)
            assertNull(serverFailure.get())
            assertEquals(spaceIdentity.size, error.requiredBytes)
            assertEquals(0L, error.availableBytes)
            assertEquals(listOf("/api/v1/join"), requests.toList())
            assertTrue(dir.listFiles()!!.isEmpty())

            // A successful delete proves the failed preload did not leave a process-wide pin.
            val wouldBeEntry = File(dir, "${spaceIdentity.sha256}-${spaceIdentity.size}.media")
            wouldBeEntry.writeBytes(byteArrayOf(1))
            assertTrue(cache.delete(wouldBeEntry))

            val verifiedHit = File(dir, "${identity.sha256}-${identity.size}.media").apply { writeBytes(bytes) }
            assertEquals(verifiedHit, cache.download(client, identity, { true }, { _, _ -> }))
            assertEquals(listOf("/api/v1/join"), requests.toList())
        } finally {
            server.close()
            serverThread.join(1000)
            dir.deleteRecursively()
        }
    }
}
