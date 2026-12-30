package com.tucavr.sync

import android.content.Context
import java.io.File
import java.io.FileOutputStream

/**
 * Keeps the calibration Sound Sync Test clip bundled inside the APK assets
 * and extracted to app-private storage so it is always available on-device
 * and can be imported into the verified preload cache with zero LAN download.
 */
internal object SyncTestAsset {
    const val FILE_NAME = "Audio_Video_Sync_Test.51.mp4"
    const val ASSET_PATH = "calibration/$FILE_NAME"
    const val CHIRP_FILE_NAME = "AutoCalib_Chirp.51.mp4"
    const val CHIRP_ASSET_PATH = "calibration/$CHIRP_FILE_NAME"

    private val extractLock = Any()

    fun targetFile(context: Context): File = File(File(context.filesDir, "calibration"), FILE_NAME)

    fun chirpTargetFile(context: Context): File = File(File(context.filesDir, "calibration"), CHIRP_FILE_NAME)

    fun ensureExtracted(context: Context): File = ensureAssetExtracted(context, FILE_NAME, ASSET_PATH)

    fun ensureChirpExtracted(context: Context): File = ensureAssetExtracted(context, CHIRP_FILE_NAME, CHIRP_ASSET_PATH)

    fun isCalibrationClip(name: String?): Boolean =
        name.equals(FILE_NAME, ignoreCase = true) ||
            name.equals("Audio_Video_Sync_Test.mp4", ignoreCase = true) ||
            name.equals(CHIRP_FILE_NAME, ignoreCase = true)

    fun isChirpClip(name: String?): Boolean = name.equals(CHIRP_FILE_NAME, ignoreCase = true)

    private fun ensureAssetExtracted(context: Context, fileName: String, assetPath: String): File =
        synchronized(extractLock) {
            val dest = File(File(context.filesDir, "calibration"), fileName)
            val dir = dest.parentFile ?: context.filesDir
            if (!dir.exists()) dir.mkdirs()

            val expectedSize =
                runCatching {
                    context.assets.openFd(assetPath).use { it.length }
                }.getOrDefault(-1L)

            if (dest.isFile && dest.length() > 0L && (expectedSize <= 0L || dest.length() == expectedSize)) {
                return@synchronized dest
            }

            val tmp = File(dir, "$fileName.tmp")
            if (tmp.exists()) tmp.delete()
            context.assets.open(assetPath).use { input ->
                FileOutputStream(tmp).use { output ->
                    val buffer = ByteArray(128 * 1024)
                    while (true) {
                        val n = input.read(buffer)
                        if (n < 0) break
                        output.write(buffer, 0, n)
                    }
                    output.fd.sync()
                }
            }
            if (dest.exists() && !dest.delete()) {
                tmp.delete()
                error("Could not replace extracted sync test asset")
            }
            if (!tmp.renameTo(dest)) {
                tmp.delete()
                error("Could not publish extracted sync test asset")
            }
            dest
        }
}
