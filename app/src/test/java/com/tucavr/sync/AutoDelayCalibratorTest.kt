package com.tucavr.sync

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlin.random.Random

class AutoDelayCalibratorTest {
    private fun synthesize(
        denonMinusQuestMs: Double,
        denonAmp: Double = 0.25,
        questAmp: Double = 0.65,
        noiseAmp: Double = 0.015,
        echoDelayMs: Double? = null,
        echoAmp: Double = 0.08,
        outlierPulseIndex: Int? = null,
        outlierOffsetMs: Double = 140.0,
    ): FloatArray {
        val sr = AutoDelayCalibrator.SAMPLE_RATE_HZ
        val buf = FloatArray((sr * 2.55).roundToInt())
        val up = AutoDelayCalibrator.buildChirp(sr, AutoDelayCalibrator.F_LOW_HZ, AutoDelayCalibrator.F_HIGH_HZ, AutoDelayCalibrator.CHIRP_DURATION_SEC)
        val down = AutoDelayCalibrator.buildChirp(sr, AutoDelayCalibrator.F_HIGH_HZ, AutoDelayCalibrator.F_LOW_HZ, AutoDelayCalibrator.CHIRP_DURATION_SEC)
        val micLatencySec = 0.123 // Arbitrary OS mic latency — must cancel out completely!
        val rng = Random(42)

        for (i in buf.indices) {
            buf[i] = ((rng.nextDouble() * 2.0 - 1.0) * noiseAmp).toFloat()
        }
        AutoDelayCalibrator.PULSE_TIMES_SEC.forEachIndexed { idx, denonSec ->
            val questSec = AutoDelayCalibrator.QUEST_PULSE_TIMES_SEC[idx]
            val qStart = ((questSec + micLatencySec) * sr).roundToInt()
            val extraMs = if (outlierPulseIndex == idx) outlierOffsetMs else 0.0
            val dStart = ((denonSec + micLatencySec + (denonMinusQuestMs + extraMs) / 1000.0) * sr).roundToInt()
            for (k in down.indices) {
                val qi = qStart + k
                if (qi in buf.indices) buf[qi] += (questAmp * down[k]).toFloat()
            }
            for (k in up.indices) {
                val di = dStart + k
                if (di in buf.indices) buf[di] += (denonAmp * up[k]).toFloat()
                if (echoDelayMs != null) {
                    val ei = di + (echoDelayMs * sr / 1000.0).roundToInt()
                    if (ei in buf.indices) buf[ei] += (echoAmp * up[k]).toFloat()
                }
            }
        }
        return buf
    }

    @Test
    fun detectsPositiveDenonLagAndComputesNegativeDelayAdjustment() {
        // Denon arrives 30 ms AFTER Quest when currentDelayMs = 0 -> recommend -30 ms.
        val pcm = synthesize(denonMinusQuestMs = 30.0)
        val res = AutoDelayCalibrator.analyze(pcm, currentDelayMs = 0)
        assertTrue(res.errorMessage ?: "ok", res.ok)
        assertEquals(3, res.matchedPairs)
        assertTrue("delta=${res.measuredDeltaMs}", abs(res.measuredDeltaMs - 30.0) < 0.5)
        assertEquals(-30, res.recommendedDelayMs)
    }

    @Test
    fun detectsNegativeDenonLagStartingFromExistingOffset() {
        // Already at -30 ms, Denon arrives 14 ms BEFORE Quest -> recommend -16 ms.
        val pcm = synthesize(denonMinusQuestMs = -14.0)
        val res = AutoDelayCalibrator.analyze(pcm, currentDelayMs = -30)
        assertTrue(res.errorMessage ?: "ok", res.ok)
        assertEquals(3, res.matchedPairs)
        assertTrue("delta=${res.measuredDeltaMs}", abs(res.measuredDeltaMs - (-14.0)) < 0.5)
        assertEquals(-16, res.recommendedDelayMs)
    }

    @Test
    fun survivesRoomEchoAndOutlierPulse() {
        val pcm = synthesize(
            denonMinusQuestMs = 42.5,
            noiseAmp = 0.03,
            echoDelayMs = 18.0,
            echoAmp = 0.10,
            outlierPulseIndex = 1,
            outlierOffsetMs = 140.0,
        )
        val res = AutoDelayCalibrator.analyze(pcm, currentDelayMs = 0)
        assertTrue(res.errorMessage ?: "ok", res.ok)
        assertEquals(2, res.matchedPairs)
        assertTrue("delta=${res.measuredDeltaMs}", abs(res.measuredDeltaMs - 42.5) < 0.6)
        assertTrue("rec=${res.recommendedDelayMs}", res.recommendedDelayMs in -43..-42)
    }

    @Test
    fun detectsExactZeroMsWith20xLouderDenonSpeaker() {
        // Interleaved +300 ms offset lets Quest strap speakers stay crisp even when Denon is 20x louder!
        val pcm = synthesize(denonMinusQuestMs = 0.0, denonAmp = 0.80, questAmp = 0.04, noiseAmp = 0.002)
        val res = AutoDelayCalibrator.analyze(pcm, currentDelayMs = -30)
        assertTrue("${res.errorMessage} ${res.debugInfo}", res.ok)
        assertEquals(3, res.matchedPairs)
        assertTrue("delta=${res.measuredDeltaMs}", abs(res.measuredDeltaMs) < 0.5)
        assertEquals(-30, res.recommendedDelayMs)
    }

    @Test
    fun failsGracefullyWhenQuestSpeakerIsSilent() {
        val pcm = synthesize(denonMinusQuestMs = 30.0, questAmp = 0.0)
        val res = AutoDelayCalibrator.analyze(pcm, currentDelayMs = 0)
        assertFalse(res.ok)
        assertTrue(res.errorMessage!!.contains("Quest"))
    }

    @Test
    fun failsGracefullyWhenDenonIsSilent() {
        val pcm = synthesize(denonMinusQuestMs = 30.0, denonAmp = 0.0)
        val res = AutoDelayCalibrator.analyze(pcm, currentDelayMs = 0)
        assertFalse(res.ok)
        assertTrue(res.errorMessage!!.contains("Denon"))
    }
}
