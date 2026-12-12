package dev.homewatch.network

import java.io.Closeable
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import okhttp3.Call
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONArray
import org.json.JSONObject

class ApiClient(
    private val baseUrl: ServerUrl,
    private val token: () -> String,
    httpClient: OkHttpClient = OkHttpClient(),
    private val onArmCall: (Call) -> Unit = {},
) {
    private val http = httpClient.newBuilder()
        .followRedirects(false)
        .followSslRedirects(false)
        .pingInterval(30, TimeUnit.SECONDS)
        .build()
    private val liveHttp = http.newBuilder()
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    private val armHttp = http.newBuilder()
        .callTimeout(10, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        .build()

    fun status(): Status =
        executeJson(request("/api/status").get().build(), ApiJson::parseStatus)

    fun setArmed(armed: Boolean): Status =
        postArm("/api/arm", JSONObject().put("armed", armed), ApiJson::parseStatus)

    fun autoArm(baseline: ArmBaseline): Status =
        postArm("/api/auto-arm", baseline.body(), ApiJson::parseStatus)

    fun lease(
        baseline: ArmBaseline, leaseId: String?, operationId: String? = null, expectedOperationId: String? = null,
    ): Lease =
        postArm("/api/lease", baseline.body().put("ttl_s", 3600)
            .put("lease_id", leaseId ?: JSONObject.NULL).put("operation_id", operationId)
            .put("expected_operation_id", expectedOperationId)) {
            val lease = ApiJson.parseLease(it)
            check(lease.id.isNotBlank() && lease.expiresInS > 0)
            check(lease.operationId == null || lease.operationId == operationId)
            check(it.getLong("arm_rev") == baseline.rev + if (leaseId == null) 1 else 0)
            lease
        }

    private fun ArmBaseline.body() = JSONObject().put("instance_id", instanceId)
        .put("expected_rev", rev)

    private fun <T> postArm(path: String, json: JSONObject, parse: (JSONObject) -> T): T {
        val body = json.toString().toRequestBody(JSON_MEDIA_TYPE)
        return executeJson(request(path).post(body).build(), parse)
    }

    fun events(limit: Int = 50, before: Long? = null): List<Event> {
        require(limit in 1..200) { "Limit must be between 1 and 200" }
        require(before == null || before > 0) { "Before must be positive" }
        val path = buildString {
            append("/api/events?limit=").append(limit)
            before?.let { append("&before=").append(it) }
        }
        return executeBody(request(path).get().build()) { ApiJson.parseEvents(JSONArray(it)) }
    }

    fun snapshot(eventId: Long): ByteArray {
        require(eventId > 0) { "Event ID must be positive" }
        return execute(request("/api/events/$eventId/snapshot").get().build()).use { response ->
            response.body?.bytes() ?: throw ApiException(response.code, "Missing response body")
        }
    }

    fun openLive(): LiveStream {
        val response = execute(request("/api/live.mjpg").get().build(), liveHttp)
        val body = response.body
        val contentType = body?.contentType()
        val boundary = contentType?.parameter("boundary")
        if (body == null || contentType?.type != "multipart" || boundary.isNullOrBlank()) {
            response.close()
            throw ApiException(response.code, "Invalid live stream response")
        }
        return LiveStream(response, MjpegParser(boundary))
    }

    fun openWebSocket(listener: WebSocketListener): WebSocket =
        http.newWebSocket(request("/api/ws").get().build(), listener)

    internal val webSocketPingIntervalMillis: Long
        get() = http.pingIntervalMillis.toLong()

    private fun <T> executeJson(request: Request, parse: (JSONObject) -> T): T =
        executeBody(request, armHttp) { parse(JSONObject(it)) }

    private fun <T> executeBody(request: Request, client: OkHttpClient = http, parse: (String) -> T): T =
        execute(request, client).use { response ->
            val body = response.body?.string()
                ?: throw ApiException(response.code, "Missing response body")
            try {
                parse(body)
            } catch (error: ApiException) {
                throw error
            } catch (error: Exception) {
                throw ApiException(response.code, "Invalid API response", error)
            }
        }

    private fun execute(request: Request, client: OkHttpClient = http): Response {
        val call = client.newCall(request)
        if (client === armHttp) onArmCall(call)
        val response = call.execute()
        if (!response.isSuccessful) {
            val code = response.code
            response.close()
            throw ApiException(code, "API request failed with HTTP $code")
        }
        return response
    }

    private fun request(path: String): Request.Builder {
        require(path.startsWith('/') && !path.startsWith("//")) { "Path must be relative to the server" }
        val bearerToken = token()
        require(bearerToken.isNotBlank()) { "Token is not configured" }
        return Request.Builder()
            .url(baseUrl.value + path)
            .header("Authorization", "Bearer $bearerToken")
    }

    companion object {
        private val JSON_MEDIA_TYPE = "application/json; charset=utf-8".toMediaType()
    }
}

class ApiException(
    val statusCode: Int,
    message: String,
    cause: Throwable? = null,
) : Exception(message, cause)

class LiveStream internal constructor(
    private val response: Response,
    private val parser: MjpegParser,
) : Closeable {
    private val closed = AtomicBoolean()

    fun nextFrame(): ByteArray? = parser.nextFrame(requireNotNull(response.body).source())

    override fun close() {
        if (closed.compareAndSet(false, true)) NetworkCloser.execute(response::close)
    }
}
