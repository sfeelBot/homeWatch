package dev.homewatch.network

import java.io.IOException
import okhttp3.Interceptor
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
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
