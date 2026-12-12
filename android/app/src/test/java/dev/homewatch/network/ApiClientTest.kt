package dev.homewatch.network

import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import okhttp3.Interceptor
import okhttp3.MediaType
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer
import okio.BufferedSource
import okio.ForwardingSource
import okio.buffer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class ApiClientTest {
    @Test
    fun restRequestsUseOnlyTheNormalizedHostAndBearerHeader() {
        val responses = ArrayDeque(
            listOf(
                """{"camera":null,"mic":null,"armed":false,"fps":0,"api":"up"}""",
                "[]",
                """{"camera":"rgb","mic":null,"armed":true,"fps":5,"api":"up"}""",
                "jpeg",
            ),
        )
        val recorder = RecordingInterceptor { responses.removeFirst() }
        val api = ApiClient(
            ServerUrl.parse("http://100.64.1.2"),
            token = { "secret-value" },
            httpClient = OkHttpClient.Builder().addInterceptor(recorder).build(),
        )

        api.status()
        api.events(limit = 20, before = 9)
        api.setArmed(true)
        api.snapshot(9)

        assertEquals(listOf("GET", "GET", "POST", "GET"), recorder.requests.map { it.method })
        recorder.requests.forEach { request ->
            assertEquals("100.64.1.2", request.url.host)
            assertEquals(8790, request.url.port)
            assertEquals("Bearer secret-value", request.header("Authorization"))
            assertFalse(request.url.query.orEmpty().contains("secret-value"))
        }
        assertEquals("limit=20&before=9", recorder.requests[1].url.query)
        assertEquals("""{"armed":true}""", recorder.requests[2].body!!.toBuffer().readUtf8())
    }

    @Test
    fun controlRequestsHaveTenSecondCallTimeoutWhileLiveAndEventsDoNot() {
        val timeouts = mutableMapOf<String, Long>()
        val bodies = mutableMapOf<String, org.json.JSONObject>()
        val http = OkHttpClient.Builder().addInterceptor { chain ->
            val request = chain.request()
            val path = request.url.encodedPath
            timeouts[path] = chain.call().timeout().timeoutNanos()
            request.body?.let { bodies[path] = org.json.JSONObject(it.toBuffer().readUtf8()) }
            val json = when (path) {
                "/api/events" -> "[]"
                "/api/lease" -> """{"lease_id":"lease","expires_in_s":3600,"arm_rev":2,"operation_id":"start"}"""
                else -> """{"camera":null,"mic":null,"armed":true,"fps":0,"api":"up","arm_rev":2,"instance_id":"server"}"""
            }
            val type = if (path == "/api/live.mjpg") "multipart/x-mixed-replace; boundary=frame"
                else "application/json"
            Response.Builder().request(request).protocol(Protocol.HTTP_1_1)
                .code(200).message("test").body(json.toResponseBody(type.toMediaType())).build()
        }.build()
        val client = ApiClient(ServerUrl.parse("http://127.0.0.1"), { "test" }, http)

        val baseline = ArmBaseline("server", 1)
        client.status()
        client.setArmed(false)
        client.autoArm(baseline)
        assertEquals("start", client.lease(baseline, null, "start").operationId)
        client.events()
        client.openLive().close()

        for (path in listOf("/api/status", "/api/arm", "/api/auto-arm", "/api/lease")) {
            assertEquals(TimeUnit.SECONDS.toNanos(10), timeouts[path])
        }
        assertEquals(0L, timeouts["/api/live.mjpg"])
        assertEquals(0L, timeouts["/api/events"])
        assertEquals(setOf("expected_rev", "instance_id", "lease_id", "ttl_s", "operation_id"),
            bodies.getValue("/api/lease").keys().asSequence().toSet())
        assertEquals("start", bodies.getValue("/api/lease").getString("operation_id"))
        assertEquals(3600, bodies.getValue("/api/lease").getInt("ttl_s"))
        assertEquals(1, bodies.getValue("/api/auto-arm").getInt("expected_rev"))
        client.lease(baseline.copy(rev = 2), "lease", "start", "previous")
        assertEquals("previous", bodies.getValue("/api/lease").getString("expected_operation_id"))
    }

    @Test
    fun rejectsInvalidPagingWithoutSendingARequest() {
        val recorder = RecordingInterceptor { "[]" }
        val api = ApiClient(
            ServerUrl.parse("http://127.0.0.1"),
            token = { "token" },
            httpClient = OkHttpClient.Builder().addInterceptor(recorder).build(),
        )

        assertThrows(IllegalArgumentException::class.java) { api.events(limit = 0) }
        assertThrows(IllegalArgumentException::class.java) { api.events(before = 0) }
        assertTrue(recorder.requests.isEmpty())
    }

    @Test
    fun reportsHttpStatusWithoutReturningTheResponseBody() {
        val recorder = RecordingInterceptor(responseCode = 401) { "sensitive server detail" }
        val api = ApiClient(
            ServerUrl.parse("http://127.0.0.1"),
            token = { "wrong-token" },
            httpClient = OkHttpClient.Builder().addInterceptor(recorder).build(),
        )

        val error = assertThrows(ApiException::class.java) { api.status() }
        assertEquals(401, error.statusCode)
        assertFalse(error.message.orEmpty().contains("sensitive server detail"))
    }

    @Test
    fun webSocketUsesAPingIntervalToDetectDeadConnections() {
        val api = ApiClient(
            ServerUrl.parse("http://127.0.0.1"),
            token = { "token" },
        )

        assertEquals(30_000L, api.webSocketPingIntervalMillis)
    }

    @Test
    fun liveStreamCloseNeverClosesTheNetworkResponseOnItsCaller() {
        val caller = Thread.currentThread()
        val closedOn = AtomicReference<Thread>()
        val closed = CountDownLatch(1)
        val source = object : ForwardingSource(Buffer()) {
            override fun close() {
                closedOn.set(Thread.currentThread())
                closed.countDown()
                super.close()
            }
        }.buffer()
        val body = object : ResponseBody() {
            override fun contentType(): MediaType? = null
            override fun contentLength(): Long = -1
            override fun source(): BufferedSource = source
        }
        val response = Response.Builder()
            .request(Request.Builder().url("http://127.0.0.1:8790/api/live.mjpg").build())
            .protocol(Protocol.HTTP_1_1)
            .code(200)
            .message("test")
            .body(body)
            .build()

        LiveStream(response, MjpegParser("frame")).close()

        assertTrue(closed.await(2, TimeUnit.SECONDS))
        assertFalse(caller === closedOn.get())
    }
}

private class RecordingInterceptor(
    private val responseCode: Int = 200,
    private val body: () -> String,
) : Interceptor {
    val requests = mutableListOf<Request>()

    override fun intercept(chain: Interceptor.Chain): Response {
        requests += chain.request()
        return Response.Builder()
            .request(chain.request())
            .protocol(Protocol.HTTP_1_1)
            .code(responseCode)
            .message("test")
            .body(body().toResponseBody("application/json".toMediaType()))
            .build()
    }
}

@Throws(IOException::class)
private fun okhttp3.RequestBody.toBuffer() = okio.Buffer().also(::writeTo)
