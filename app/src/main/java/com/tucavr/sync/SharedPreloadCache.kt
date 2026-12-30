package com.tucavr.sync

import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.concurrent.CancellationException

internal class CorruptPreloadEntryException : IllegalStateException(
    "Cached media failed verification. Exit the app completely, reopen without joining a preload session, and delete the cached file before retrying."
)

internal class InsufficientPreloadSpaceException(
    val requiredBytes: Long,
    val availableBytes: Long,
) : IllegalStateException(
    "Not enough free storage to preload this movie (requires $requiredBytes bytes; $availableBytes available)."
)

/** Content-addressed files are never exposed before complete verification. */
internal class SharedPreloadCache(
    private val directory: File,
    private val usableSpace: (File) -> Long = { it.usableSpace },
) {
    companion object {
        // Native opens are asynchronous and do not yet expose retirement. Keep pins for
        // the process lifetime, including across Activity recreation and cache instances.
        private val lock = Any()
        private val pinned = mutableSetOf<File>()

        internal fun hasEnoughSpace(requiredBytes: Long, availableBytes: Long): Boolean =
            requiredBytes >= 0 && availableBytes >= 0 && availableBytes >= requiredBytes
    }
    private fun target(identity: SharedServerClient.Identity) = File(directory, "${identity.sha256}-${identity.size}.media")

    fun files(): List<File> = directory.listFiles()?.filter { it.isFile && it.name.matches(Regex("[0-9a-f]{64}-[0-9]+\\.media")) } ?: emptyList()

    fun delete(file: File): Boolean = synchronized(lock) {
        val canonical = file.canonicalFile
        canonical.parentFile == directory.canonicalFile && canonical !in pinned && file in files() && file.delete()
    }

    internal fun pin(identity: SharedServerClient.Identity): File = synchronized(lock) {
        target(identity).also { pinned.add(it.canonicalFile) }
    }

    private fun publish(partial: File, dest: File) = synchronized(lock) {
        // Never replace an existing file: another native generation may still use it.
        check(!dest.exists()) { "Cache entry already exists; restart and delete it before retrying" }
        check(partial.renameTo(dest)) { "Cannot publish verified file" }
    }

    internal fun verifiedExisting(dest: File, identity: SharedServerClient.Identity, active: () -> Boolean): Boolean {
        if (!dest.exists()) return false
        val valid = try {
            dest.isFile && verify(dest.inputStream(), identity, active)
        } catch (_: IOException) {
            false
        }
        if (!valid) throw CorruptPreloadEntryException()
        return true
    }

    fun download(client: SharedServerClient, identity: SharedServerClient.Identity, active: () -> Boolean, progress: (Long, Long) -> Unit, importDirectory: File? = null): File {
        directory.mkdirs()
        check(directory.isDirectory)
        val cacheEntry = target(identity)
        // A verified cache hit needs no new capacity, even when the device is nearly full.
        if (cacheEntry.exists()) {
            val existing = pin(identity)
            if (verifiedExisting(existing, identity, active)) return existing
        }
        val available = usableSpace(directory)
        if (!hasEnoughSpace(identity.size, available)) {
            throw InsufficientPreloadSpaceException(identity.size, available)
        }
        // Pin and deletion use the same process-wide lock before creating a new entry.
        val dest = pin(identity)
        // Another in-process download may have completed while space was checked.
        if (verifiedExisting(dest, identity, active)) return dest
        // A filename only selects a candidate. Copy into our private cache while hashing;
        // never play a mutable external file merely because its name or size matches.
        if (importDirectory != null && identity.name.isNotEmpty() && identity.name != "." && identity.name != ".." &&
            !identity.name.contains('/') && !identity.name.contains('\\')) {
            val candidate = File(importDirectory, identity.name)
            if (runCatching { candidate.isFile && candidate.length() == identity.size && candidate.canonicalFile.parentFile == importDirectory.canonicalFile }.getOrDefault(false)) {
                val imported = File.createTempFile("preload-", ".partial", directory)
                try {
                    val matches = candidate.inputStream().use { input ->
                        FileOutputStream(imported).use { out ->
                            val digest = MessageDigest.getInstance("SHA-256")
                            val buffer = ByteArray(128 * 1024)
                            var count = 0L
                            while (true) {
                                if (!active()) throw CancellationException()
                                val n = input.read(buffer)
                                if (n < 0) break
                                count += n
                                if (count > identity.size) break
                                digest.update(buffer, 0, n)
                                out.write(buffer, 0, n)
                                progress(count, identity.size)
                            }
                            out.fd.sync()
                            count == identity.size && hex(digest.digest()) == identity.sha256
                        }
                    }
                    if (matches) {
                        if (!active()) throw CancellationException()
                        publish(imported, dest)
                        return dest
                    }
                } finally { imported.delete() }
            }
        }
        val partial = File.createTempFile("preload-", ".partial", directory)
        try {
            val conn = URL(client.mediaUrl(identity.mediaId)).openConnection() as HttpURLConnection
            try {
                conn.instanceFollowRedirects = false
                conn.connectTimeout = 5000
                conn.readTimeout = 15000
                conn.setRequestProperty("Authorization", client.authorizationHeader())
                conn.setRequestProperty("Accept-Encoding", "identity")
                check(conn.responseCode == 200) { "Download failed" }
                val length = conn.getHeaderFieldLong("Content-Length", -1)
                require(length == -1L || length == identity.size)
                FileOutputStream(partial).use { out ->
                    conn.inputStream.use { input ->
                        val digest = MessageDigest.getInstance("SHA-256")
                        val buffer = ByteArray(128 * 1024)
                        var count = 0L
                        while (true) {
                            if (!active()) throw CancellationException()
                            val n = input.read(buffer)
                            if (n < 0) break
                            count += n
                            require(count <= identity.size)
                            digest.update(buffer, 0, n)
                            out.write(buffer, 0, n)
                            progress(count, identity.size)
                        }
                        require(count == identity.size && hex(digest.digest()) == identity.sha256) { "Media verification failed" }
                    }
                    out.fd.sync()
                }
            } finally { conn.disconnect() }
            if (!active()) throw CancellationException()
            // rename is atomic within this directory; no unverified target is published.
            publish(partial, dest)
            return dest
        } finally { partial.delete() }
    }

    internal fun verify(input: InputStream, identity: SharedServerClient.Identity, active: () -> Boolean): Boolean = input.use {
        val digest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(128 * 1024)
        var count = 0L
        while (true) {
            if (!active()) throw CancellationException()
            val n = it.read(buffer)
            if (n < 0) break
            count += n
            if (count > identity.size) return false
            digest.update(buffer, 0, n)
        }
        count == identity.size && hex(digest.digest()) == identity.sha256
    }

    private fun hex(bytes: ByteArray) = bytes.joinToString("") { "%02x".format(it) }
}
