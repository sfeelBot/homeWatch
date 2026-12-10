package dev.homewatch.alerts

import dev.homewatch.network.EventKind
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AlertConnectionTest {
    @Test
    fun failuresReconnectWithCappedBackoffAndSuccessResetsIt() {
        val harness = Harness()
        val connection = harness.connection()

        connection.start()
        harness.failCurrent()
        harness.runNext(0)
        harness.runNext(1_000)
        harness.failCurrent()
        harness.runNext(0)
        harness.runNext(2_000)
        harness.openCurrent()
        harness.failCurrent()
        harness.runNext(0)

        assertEquals(1_000L, harness.tasks.single().delayMillis)
    }

    @Test
    fun confirmedUnauthorizedStopsWithoutRetrying() {
        val harness = Harness(unauthorized = true)
        val connection = harness.connection()

        connection.start()
        harness.failCurrent()
        harness.runNext(0)

        assertTrue(harness.unauthorizedReported)
        assertTrue(harness.tasks.isEmpty())
        assertEquals(1, harness.listeners.size)
    }

    @Test
    fun eachValidSocketMessageProducesOneEvent() {
        val harness = Harness()
        val connection = harness.connection()
        connection.start()

        harness.listeners.single().onMessage(
            harness.sockets.single(),
            """{"id":7,"ts":"2026-12-10T01:02:03Z","kind":"person","source":"rgb","detail":{},"has_snapshot":true}""",
        )

        assertEquals(listOf(7L), harness.eventIds)
        assertEquals(EventKind.PERSON, harness.eventKinds.single())
    }

    @Test
    fun stopCancelsTheSocketOffItsCallerThread() {
        val harness = Harness()
        val connection = harness.connection()
        connection.start()
        val socket = harness.sockets.single()
        val caller = Thread.currentThread()

        connection.stop()

        assertTrue(socket.cancelled.await(2, TimeUnit.SECONDS))
        assertFalse(caller === socket.cancelledOn.get())
    }
}

private class Harness(private val unauthorized: Boolean = false) {
    data class Task(val delayMillis: Long, val command: Runnable)

    val listeners = mutableListOf<WebSocketListener>()
    val sockets = mutableListOf<FakeSocket>()
    val tasks = mutableListOf<Task>()
    val eventIds = mutableListOf<Long>()
    val eventKinds = mutableListOf<EventKind>()
    var unauthorizedReported = false

    fun connection() = AlertConnection(
        openWebSocket = { listener ->
            listeners += listener
            FakeSocket().also(sockets::add)
        },
        confirmUnauthorized = { unauthorized },
        schedule = { delay, command -> tasks += Task(delay, command) },
        onEvent = { event ->
            eventIds += event.id
            eventKinds += event.kind
        },
        onUnauthorized = { unauthorizedReported = true },
    )

    fun failCurrent() {
        listeners.last().onFailure(sockets.last(), IOException("offline"), null)
    }

    fun openCurrent() {
        listeners.last().onOpen(sockets.last(), response(sockets.last().request()))
    }

    fun runNext(expectedDelay: Long) {
        val task = tasks.removeAt(0)
        assertEquals(expectedDelay, task.delayMillis)
        task.command.run()
    }
}

private class FakeSocket : WebSocket {
    private val request = Request.Builder().url("http://127.0.0.1:8790/api/ws").build()
    val cancelled = CountDownLatch(1)
    val cancelledOn = AtomicReference<Thread>()

    override fun request(): Request = request
    override fun queueSize(): Long = 0
    override fun send(text: String): Boolean = false
    override fun send(bytes: okio.ByteString): Boolean = false
    override fun close(code: Int, reason: String?): Boolean = true
    override fun cancel() {
        cancelledOn.set(Thread.currentThread())
        cancelled.countDown()
    }
}

private fun response(request: Request) = Response.Builder()
    .request(request)
    .protocol(okhttp3.Protocol.HTTP_1_1)
    .code(101)
    .message("switching protocols")
    .build()
