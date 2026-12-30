package com.tucavr.sync

import org.junit.Assert.*
import org.junit.Test

class SharedPreloadRetryTest {
    @Test fun backoffCancellationAndReset() {
        val retry = SharedPreloadRetry()
        assertTrue(retry.mayRetry(0))
        retry.failed(100)
        assertFalse(retry.mayRetry(2099))
        assertTrue(retry.mayRetry(2100))
        retry.cancel()
        assertFalse(retry.mayRetry(999999))
        retry.reset()
        assertTrue(retry.mayRetry(0))
    }

    @Test fun failureDelayIsCappedAndSuccessResetsIt() {
        val retry = SharedPreloadRetry()
        repeat(20) { retry.failed(0) }
        assertFalse(retry.mayRetry(29999))
        assertTrue(retry.mayRetry(30000))
        retry.succeeded()
        assertTrue(retry.mayRetry(0))
    }
}