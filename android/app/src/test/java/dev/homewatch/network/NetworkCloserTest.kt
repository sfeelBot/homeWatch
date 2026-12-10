package dev.homewatch.network

import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class NetworkCloserTest {
    @Test
    fun closeFailureDoesNotEscapeTheWorker() {
        val uncaught = CountDownLatch(1)
        val started = CountDownLatch(1)
        NetworkCloser.execute {
            Thread.currentThread().uncaughtExceptionHandler = Thread.UncaughtExceptionHandler { _, _ ->
                uncaught.countDown()
            }
            started.countDown()
            throw IOException("synthetic close failure")
        }
        assertTrue(started.await(2, TimeUnit.SECONDS))
        assertFalse(uncaught.await(500, TimeUnit.MILLISECONDS))

        val completed = CountDownLatch(1)
        NetworkCloser.execute { completed.countDown() }
        assertTrue(completed.await(2, TimeUnit.SECONDS))
    }
}
