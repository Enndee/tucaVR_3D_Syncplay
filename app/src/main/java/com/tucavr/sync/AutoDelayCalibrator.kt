package com.tucavr.sync

import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * Pure-JVM matched-filter acoustic delay estimator using 3 interleaved orthogonal linear chirps:
 *   - Up-chirp  (1 kHz -> 6 kHz, 120 ms): played by Denon 5.1 AVR at [0.35, 0.95, 1.55] s.
 *   - Down-chirp (6 kHz -> 1 kHz, 120 ms): played by the active Quest headset at [0.65, 1.25, 1.85] s (+300 ms offset).
 *
 * Separating Denon and Quest chirps by +300 ms prevents loud AVR speakers from masking the
 * smaller Quest strap speakers during normalized cross-correlation and shortens each capture to ~2.5 s.
 *
 * Sign convention matches `rust/audio/src/route_mute.rs` & `rust/core/src/playback.rs`:
 *   - Positive `local_delay_ms` advances Quest ahead of Denon (Denon sounds later).
 *   - Negative `local_delay_ms` delays Quest behind Denon (Denon sounds earlier).
 *   - Therefore if Denon arrives after expected (`deltaMs = tDenon - (tQuest - QUEST_OFFSET_SEC) > 0`),
 *     subtract `deltaMs` from `currentDelayMs`.
 */
object AutoDelayCalibrator {
    const val CHIRP_FILE_NAME = "AutoCalib_Chirp.51.mp4"
    const val SAMPLE_RATE_HZ = 48_000
    const val WORK_SAMPLE_RATE_HZ = 16_000
    const val CHIRP_DURATION_SEC = 0.120
    const val F_LOW_HZ = 1_000.0
    const val F_HIGH_HZ = 6_000.0
    const val QUEST_OFFSET_SEC = 0.300
    const val MIN_PULSE_SPACING_SEC = 0.40
    const val MAX_PAIR_OFFSET_SEC = 0.25
    const val MAX_CONSISTENCY_ERROR_MS = 15.0
    const val MIN_REQUIRED_PAIRS = 2
    const val MIN_SNR_RATIO = 8.0
    const val MIN_NCC = 0.15

    /** Start timestamps (seconds) of the 3 Denon up-chirps in AutoCalib_Chirp.51.mp4. */
    val PULSE_TIMES_SEC = doubleArrayOf(0.35, 0.95, 1.55)
    /** Start timestamps (seconds) of the 3 Quest down-chirps emitted by Rust Oboe injector. */
    val QUEST_PULSE_TIMES_SEC = doubleArrayOf(0.65, 1.25, 1.85)

    data class PairMeasurement(
        val questTimeSec: Double,
        val denonTimeSec: Double,
        val deltaMs: Double,
        val questSnr: Double,
        val denonSnr: Double,
    )

    data class CalibrationResult(
        val ok: Boolean,
        val currentDelayMs: Int,
        val measuredDeltaMs: Double,
        val recommendedDelayMs: Int,
        val matchedPairs: Int,
        val spreadMs: Double,
        val denonPeakSnr: Double,
        val questPeakSnr: Double,
        val errorMessage: String? = null,
        val pairs: List<PairMeasurement> = emptyList(),
        val debugInfo: String = "",
    )

    internal fun buildChirp(sampleRate: Int, f0: Double, f1: Double, durationSec: Double): DoubleArray {
        val n = (sampleRate * durationSec).roundToInt()
        val out = DoubleArray(n)
        val k = (f1 - f0) / durationSec
        for (i in 0 until n) {
            val t = i.toDouble() / sampleRate
            val win = 0.5 * (1.0 - cos(2.0 * PI * i / (n - 1)))
            val phase = 2.0 * PI * (f0 * t + 0.5 * k * t * t)
            out[i] = win * sin(phase)
        }
        return out
    }

    /** 15-tap Hamming-windowed sinc low-pass filter (~6.7 kHz cutoff at 48 kHz) then 3:1 decimate. */
    internal fun decimate48kTo16k(input: FloatArray): DoubleArray {
        val taps = 15
        val half = taps / 2
        val cutoff = 6_700.0 / SAMPLE_RATE_HZ
        val kernel = DoubleArray(taps)
        var sum = 0.0
        for (i in 0 until taps) {
            val x = (i - half).toDouble()
            val sinc = if (x == 0.0) 2.0 * cutoff else sin(2.0 * PI * cutoff * x) / (PI * x)
            val win = 0.54 - 0.46 * cos(2.0 * PI * i / (taps - 1))
            val v = sinc * win
            kernel[i] = v
            sum += v
        }
        for (i in 0 until taps) kernel[i] /= sum

        val outLen = input.size / 3
        val out = DoubleArray(outLen)
        for (o in 0 until outLen) {
            val center = o * 3
            var acc = 0.0
            for (k in 0 until taps) {
                val idx = center + k - half
                if (idx in input.indices) acc += input[idx] * kernel[k]
            }
            out[o] = acc
        }
        return out
    }

    /** Iterative in-place radix-2 Cooley-Tukey FFT. */
    private fun fft(re: DoubleArray, im: DoubleArray, inverse: Boolean) {
        val n = re.size
        var j = 0
        for (i in 1 until n) {
            var bit = n ushr 1
            while (j and bit != 0) {
                j = j xor bit
                bit = bit ushr 1
            }
            j = j xor bit
            if (i < j) {
                val tr = re[i]; re[i] = re[j]; re[j] = tr
                val ti = im[i]; im[i] = im[j]; im[j] = ti
            }
        }
        val sign = if (inverse) 1.0 else -1.0
        var len = 2
        while (len <= n) {
            val ang = sign * 2.0 * PI / len
            val wlenRe = cos(ang)
            val wlenIm = sin(ang)
            var i = 0
            while (i < n) {
                var wRe = 1.0
                var wIm = 0.0
                val half = len ushr 1
                for (k in 0 until half) {
                    val uRe = re[i + k]
                    val uIm = im[i + k]
                    val vRe = re[i + k + half] * wRe - im[i + k + half] * wIm
                    val vIm = re[i + k + half] * wIm + im[i + k + half] * wRe
                    re[i + k] = uRe + vRe
                    im[i + k] = uIm + vIm
                    re[i + k + half] = uRe - vRe
                    im[i + k + half] = uIm - vIm
                    val nwRe = wRe * wlenRe - wIm * wlenIm
                    wIm = wRe * wlenIm + wIm * wlenRe
                    wRe = nwRe
                }
                i += len
            }
            len = len shl 1
        }
        if (inverse) {
            val invN = 1.0 / n
            for (i in 0 until n) {
                re[i] *= invN
                im[i] *= invN
            }
        }
    }

    /** Compute linear cross-correlation `corr[n] = sum_k signal[n + k] * template[k]`. */
    internal fun crossCorrelateEnvelope(
        sigRe: DoubleArray,
        sigIm: DoubleArray,
        fftSize: Int,
        signalLen: Int,
        template: DoubleArray,
    ): DoubleArray {
        val tplRe = DoubleArray(fftSize)
        val tplIm = DoubleArray(fftSize)
        for (i in template.indices) tplRe[i] = template[i]
        fft(tplRe, tplIm, inverse = false)

        // Xcorr(s, t) = IFFT(FFT(s) * conj(FFT(t)))
        val outRe = DoubleArray(fftSize)
        val outIm = DoubleArray(fftSize)
        for (i in 0 until fftSize) {
            val sr = sigRe[i]; val si = sigIm[i]
            val tr = tplRe[i]; val ti = -tplIm[i] // conjugate
            outRe[i] = sr * tr - si * ti
            outIm[i] = sr * ti + si * tr
        }
        fft(outRe, outIm, inverse = true)

        // Compute positive correlation magnitude envelope (real part & quadrature approx via |x|).
        val valid = (signalLen - template.size).coerceAtLeast(0)
        val env = DoubleArray(valid)
        for (i in 0 until valid) env[i] = abs(outRe[i])
        return env
    }

    private data class Peak(val index: Int, val timeSec: Double, val value: Double, val snr: Double)

    private fun estimateNoiseFloor(env: DoubleArray): Double {
        if (env.isEmpty()) return 1e-9
        // Stride-sample to compute robust median magnitude quickly.
        val stride = (env.size / 4096).coerceAtLeast(1)
        val samples = DoubleArray((env.size + stride - 1) / stride)
        var n = 0
        var i = 0
        while (i < env.size) {
            samples[n++] = env[i]
            i += stride
        }
        val slice = samples.copyOf(n)
        slice.sort()
        val median = slice[slice.size / 2]
        return median.coerceAtLeast(1e-9)
    }

    private fun findPeaks(
        env: DoubleArray,
        sampleRate: Int,
        sig: DoubleArray,
        template: DoubleArray,
        tplEnergy: Double,
        requireNcc: Boolean,
        maxPeaks: Int = 4,
    ): List<Peak> {
        if (env.size < 3) return emptyList()
        val noise = estimateNoiseFloor(env)
        val minSpacing = (MIN_PULSE_SPACING_SEC * sampleRate).roundToInt()
        val minHeight = noise * MIN_SNR_RATIO

        // Build candidate list from local maxima over 50 ms windows.
        val block = (0.050 * sampleRate).roundToInt().coerceAtLeast(1)
        val candidates = ArrayList<Peak>()
        var start = 0
        while (start < env.size) {
            val end = (start + block).coerceAtMost(env.size)
            var bestIdx = start
            var bestVal = env[start]
            for (i in start + 1 until end) {
                if (env[i] > bestVal) {
                    bestVal = env[i]
                    bestIdx = i
                }
            }
            if (bestVal >= minHeight) {
                val refined = refinePeak(env, bestIdx)
                val p = Peak(bestIdx, refined / sampleRate.toDouble(), bestVal, bestVal / noise)
                // Reject cross-chirp sidelobes BEFORE non-maximum spacing suppression
                // so a 20x louder Denon up-chirp can never suppress a nearby Quest down-chirp.
                if (!requireNcc || computeNcc(p, sig, template, tplEnergy) >= MIN_NCC) {
                    candidates.add(p)
                }
            }
            start = end
        }
        candidates.sortByDescending { it.value }
        val chosen = ArrayList<Peak>()
        for (p in candidates) {
            if (chosen.size >= maxPeaks) break
            if (chosen.none { abs(it.index - p.index) < minSpacing }) {
                chosen.add(p)
            }
        }
        chosen.sortBy { it.index }
        return chosen
    }

    private fun refinePeak(env: DoubleArray, idx: Int): Double {
        if (idx <= 0 || idx >= env.lastIndex) return idx.toDouble()
        val y0 = env[idx - 1]
        val y1 = env[idx]
        val y2 = env[idx + 1]
        val denom = y0 - 2.0 * y1 + y2
        if (abs(denom) < 1e-12) return idx.toDouble()
        val offset = (0.5 * (y0 - y2) / denom).coerceIn(-0.5, 0.5)
        return idx + offset
    }

    private fun median(values: List<Double>): Double {
        val sorted = values.sorted()
        val mid = sorted.size / 2
        return if (sorted.size % 2 == 1) sorted[mid] else 0.5 * (sorted[mid - 1] + sorted[mid])
    }

    private fun computeNcc(p: Peak, sig: DoubleArray, template: DoubleArray, tplEnergy: Double): Double {
        if (tplEnergy <= 1e-12) return 0.0
        var winEnergy = 0.0
        val start = p.index
        val end = (start + template.size).coerceAtMost(sig.size)
        for (i in start until end) {
            val s = sig[i]
            winEnergy += s * s
        }
        val denom = sqrt(tplEnergy * winEnergy)
        return if (denom > 1e-12) p.value / denom else 0.0
    }

    /** Reject cross-chirp leakage using normalized cross-correlation. */
    private fun filterByNormalizedCorrelation(
        peaks: List<Peak>,
        sig: DoubleArray,
        template: DoubleArray,
    ): List<Peak> {
        var tplEnergy = 0.0
        for (v in template) tplEnergy += v * v
        if (tplEnergy <= 1e-12) return emptyList()
        return peaks.filter { p -> computeNcc(p, sig, template, tplEnergy) >= MIN_NCC }
    }

    /** Analyze a 48 kHz mono float PCM recording containing orthogonal Denon up-chirps and Quest down-chirps. */
    fun analyze(pcm48k: FloatArray, currentDelayMs: Int): CalibrationResult {
        if (pcm48k.size < SAMPLE_RATE_HZ * 3 / 2) {
            return CalibrationResult(
                ok = false,
                currentDelayMs = currentDelayMs,
                measuredDeltaMs = 0.0,
                recommendedDelayMs = currentDelayMs,
                matchedPairs = 0,
                spreadMs = 0.0,
                denonPeakSnr = 0.0,
                questPeakSnr = 0.0,
                errorMessage = "Recording too short",
                debugInfo = "samples=${pcm48k.size}",
            )
        }
        var sumSq = 0.0
        var absMax = 0.0
        for (v in pcm48k) {
            val av = abs(v.toDouble())
            if (av > absMax) absMax = av
            sumSq += v.toDouble() * v.toDouble()
        }
        val rms = sqrt(sumSq / pcm48k.size)

        val sig = decimate48kTo16k(pcm48k)
        val upTpl = buildChirp(WORK_SAMPLE_RATE_HZ, F_LOW_HZ, F_HIGH_HZ, CHIRP_DURATION_SEC)
        val downTpl = buildChirp(WORK_SAMPLE_RATE_HZ, F_HIGH_HZ, F_LOW_HZ, CHIRP_DURATION_SEC)
        var upE = 0.0; for (v in upTpl) upE += v * v
        var dnE = 0.0; for (v in downTpl) dnE += v * v

        var fftSize = 1
        while (fftSize < sig.size + upTpl.size) fftSize = fftSize shl 1

        val sigRe = DoubleArray(fftSize)
        val sigIm = DoubleArray(fftSize)
        for (i in sig.indices) sigRe[i] = sig[i]
        fft(sigRe, sigIm, inverse = false)

        val denonEnv = crossCorrelateEnvelope(sigRe, sigIm, fftSize, sig.size, upTpl)
        val questEnv = crossCorrelateEnvelope(sigRe, sigIm, fftSize, sig.size, downTpl)

        val denonRaw = findPeaks(denonEnv, WORK_SAMPLE_RATE_HZ, sig, upTpl, upE, requireNcc = false, maxPeaks = 6)
        val questRaw = findPeaks(questEnv, WORK_SAMPLE_RATE_HZ, sig, downTpl, dnE, requireNcc = false, maxPeaks = 6)
        val denonPeaks = findPeaks(denonEnv, WORK_SAMPLE_RATE_HZ, sig, upTpl, upE, requireNcc = true, maxPeaks = 4)
        val questPeaks = findPeaks(questEnv, WORK_SAMPLE_RATE_HZ, sig, downTpl, dnE, requireNcc = true, maxPeaks = 4)

        val dRawStr = denonRaw.joinToString(",") { "%.2fs/s=%.0f/n=%.2f".format(it.timeSec, it.snr, computeNcc(it, sig, upTpl, upE)) }
        val qRawStr = questRaw.joinToString(",") { "%.2fs/s=%.0f/n=%.2f".format(it.timeSec, it.snr, computeNcc(it, sig, downTpl, dnE)) }
        val debugInfo = "rms=%.4f max=%.3f dRaw=[%s] qRaw=[%s] dKept=%d qKept=%d".format(
            rms, absMax, dRawStr, qRawStr, denonPeaks.size, questPeaks.size,
        )

        val denonBestSnr = denonPeaks.maxOfOrNull { it.snr } ?: 0.0
        val questBestSnr = questPeaks.maxOfOrNull { it.snr } ?: 0.0

        if (questPeaks.size < MIN_REQUIRED_PAIRS) {
            return CalibrationResult(
                ok = false,
                currentDelayMs = currentDelayMs,
                measuredDeltaMs = 0.0,
                recommendedDelayMs = currentDelayMs,
                matchedPairs = 0,
                spreadMs = 0.0,
                denonPeakSnr = denonBestSnr,
                questPeakSnr = questBestSnr,
                errorMessage = "Quest speaker chirp too quiet — raise headset volume briefly",
                debugInfo = debugInfo,
            )
        }
        if (denonPeaks.size < MIN_REQUIRED_PAIRS) {
            return CalibrationResult(
                ok = false,
                currentDelayMs = currentDelayMs,
                measuredDeltaMs = 0.0,
                recommendedDelayMs = currentDelayMs,
                matchedPairs = 0,
                spreadMs = 0.0,
                denonPeakSnr = denonBestSnr,
                questPeakSnr = questBestSnr,
                errorMessage = "Denon chirp too quiet — check AVR volume and stay quiet",
                debugInfo = debugInfo,
            )
        }

        val rawPairs = ArrayList<PairMeasurement>()
        for (qp in questPeaks) {
            val expectedDenonTime = qp.timeSec - QUEST_OFFSET_SEC
            val match = denonPeaks.minByOrNull { abs(it.timeSec - expectedDenonTime) } ?: continue
            val deltaSec = match.timeSec - expectedDenonTime
            if (abs(deltaSec) <= MAX_PAIR_OFFSET_SEC) {
                rawPairs.add(
                    PairMeasurement(
                        questTimeSec = qp.timeSec,
                        denonTimeSec = match.timeSec,
                        deltaMs = deltaSec * 1000.0,
                        questSnr = qp.snr,
                        denonSnr = match.snr,
                    ),
                )
            }
        }
        if (rawPairs.size < MIN_REQUIRED_PAIRS) {
            return CalibrationResult(
                ok = false,
                currentDelayMs = currentDelayMs,
                measuredDeltaMs = 0.0,
                recommendedDelayMs = currentDelayMs,
                matchedPairs = rawPairs.size,
                spreadMs = 0.0,
                denonPeakSnr = denonBestSnr,
                questPeakSnr = questBestSnr,
                errorMessage = "Could not match enough chirp pairs (${rawPairs.size}/$MIN_REQUIRED_PAIRS)",
                pairs = rawPairs,
                debugInfo = debugInfo,
            )
        }

        val roughMedian = median(rawPairs.map { it.deltaMs })
        val inliers = rawPairs.filter { abs(it.deltaMs - roughMedian) <= MAX_CONSISTENCY_ERROR_MS }
        if (inliers.size < MIN_REQUIRED_PAIRS) {
            return CalibrationResult(
                ok = false,
                currentDelayMs = currentDelayMs,
                measuredDeltaMs = roughMedian,
                recommendedDelayMs = currentDelayMs,
                matchedPairs = inliers.size,
                spreadMs = 0.0,
                denonPeakSnr = denonBestSnr,
                questPeakSnr = questBestSnr,
                errorMessage = "Echo/noise too high — retry in a quieter room",
                pairs = rawPairs,
                debugInfo = debugInfo,
            )
        }

        val deltas = inliers.map { it.deltaMs }
        val finalDeltaMs = median(deltas)
        val spread = deltas.max() - deltas.min()
        // If Denon arrives AFTER expected (deltaMs > 0), Quest needs a MORE NEGATIVE local_delay_ms.
        val recommended = (currentDelayMs - finalDeltaMs).roundToInt().coerceIn(-500, 500)

        return CalibrationResult(
            ok = true,
            currentDelayMs = currentDelayMs,
            measuredDeltaMs = finalDeltaMs,
            recommendedDelayMs = recommended,
            matchedPairs = inliers.size,
            spreadMs = spread,
            denonPeakSnr = inliers.minOf { it.denonSnr },
            questPeakSnr = inliers.minOf { it.questSnr },
            pairs = inliers,
            debugInfo = debugInfo,
        )
    }

    /** Convenience wrapper for 16-bit signed PCM captured by Android AudioRecord. */
    fun analyzePcm16(pcm16: ShortArray, sampleCount: Int, currentDelayMs: Int): CalibrationResult {
        val count = sampleCount.coerceIn(0, pcm16.size)
        val floats = FloatArray(count) { pcm16[it] / 32768.0f }
        return analyze(floats, currentDelayMs)
    }
}
