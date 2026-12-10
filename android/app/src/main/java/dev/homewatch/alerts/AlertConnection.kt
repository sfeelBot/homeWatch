package dev.homewatch.alerts

import dev.homewatch.network.ApiJson
import dev.homewatch.network.NetworkCloser
import dev.homewatch.network.Event
import dev.homewatch.network.ReconnectBackoff
import java.util.concurrent.atomic.AtomicBoolean
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject

class AlertConnection(
    private val openWebSocket: (WebSocketListener) -> WebSocket,
    private val confirmUnauthorized: () -> Boolean,
    private val schedule: (Long, Runnable) -> Unit,
    private val onEvent: (Event) -> Unit,
    private val onUnauthorized: () -> Unit,
) {
    private val backoff = ReconnectBackoff()
    private var active = false
    private var connectionId = 0L
    private var socket: WebSocket? = null

    @Synchronized
    fun start() {
        if (active) return
        active = true
        connect()
    }

    @Synchronized
    fun stop() {
        active = false
        connectionId += 1
        socket?.let(::cancel)
        socket = null
    }

    @Synchronized
    private fun connect() {
        if (!active) return
        val id = ++connectionId
        val opened = openWebSocket(Listener(id))
        if (active && connectionId == id) socket = opened else cancel(opened)
    }

    @Synchronized
    private fun connected(id: Long, webSocket: WebSocket) {
        if (!active || connectionId != id) {
            cancel(webSocket)
            return
        }
        socket = webSocket
        backoff.reset()
    }

    private fun cancel(webSocket: WebSocket) =
        NetworkCloser.execute(webSocket::cancel)

    private fun failed(id: Long) {
        synchronized(this) {
            if (!active || connectionId != id) return
            socket = null
        }
        schedule(0, Runnable {
            synchronized(this) {
                if (!active || connectionId != id) return@Runnable
            }
            if (confirmUnauthorized()) {
                synchronized(this) {
                    if (!active || connectionId != id) return@Runnable
                    active = false
                }
                onUnauthorized()
                return@Runnable
            }
            val delay = synchronized(this) {
                if (!active || connectionId != id) return@Runnable
                backoff.nextDelayMillis()
            }
            schedule(delay, Runnable {
                synchronized(this) {
                    if (!active || connectionId != id) return@Runnable
                    connect()
                }
            })
        })
    }

    private inner class Listener(private val id: Long) : WebSocketListener() {
        private val ended = AtomicBoolean()

        override fun onOpen(webSocket: WebSocket, response: Response) = connected(id, webSocket)

        override fun onMessage(webSocket: WebSocket, text: String) {
            val current = synchronized(this@AlertConnection) { active && connectionId == id }
            if (!current) return
            try {
                onEvent(ApiJson.parseEvent(JSONObject(text)))
            } catch (_: Exception) {
                webSocket.close(1002, "invalid event")
            }
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            webSocket.close(code, reason)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) = finish()

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) = finish()

        private fun finish() {
            if (ended.compareAndSet(false, true)) failed(id)
        }
    }
}
