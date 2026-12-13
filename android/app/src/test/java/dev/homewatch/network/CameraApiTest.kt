package dev.homewatch.network

import java.io.InterruptedIOException
import java.util.concurrent.TimeUnit
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.SocketPolicy
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class CameraApiTest {
    @Test
    fun cooldownUsesBodyWhenRetryAfterHeaderIsMissingOrUnusable() = MockWebServer().use { server ->
        val url = ServerUrl.parse("http://127.0.0.1:${server.port}")
        val client = ApiClient(url, token = { "fixture" })
        val scope = CameraCallScope({ TimeUnit.SECONDS.toNanos(2) }, { true }, {})
        for ((header, expected) in listOf(null to 4, "invalid" to 4, "0" to 4, "2" to 2)) {
            val response = MockResponse().setResponseCode(429)
                .setBody("""{"error":"cooldown","retry_after_s":4}""")
            header?.let { response.setHeader("Retry-After", it) }
            server.enqueue(response)
            val error = assertThrows(ApiException::class.java) {
                client.switchCamera(scope, "webcam:0", "request_001")
            }
            assertEquals(429, error.statusCode)
            assertEquals(expected, error.retryAfterS)
        }
    }

    @Test
    fun parsesCameraChoicesAndOperationIdentity() {
        val camera = ApiJson.parseCamera(JSONObject("""
            {"choice":"webcam:64","kind":"rgb","instance_id":"process",
             "options":[{"choice":"webcam:64","available":null}]}
        """.trimIndent()))
        assertEquals("webcam:64", camera.choice)
        assertEquals(CameraMode.RGB, camera.kind)
        assertNull(camera.options.single().available)
        val status = ApiJson.parseStatus(JSONObject("""
            {"camera":"rgb","mic":null,"armed":true,"fps":6,"api":"up",
             "instance_id":"process","arm_rev":1,"camera_choice":"webcam:64",
             "camera_switch":{"request_id":"request_001","target":"auto",
                              "state":"failed","error":"timeout"}}
        """.trimIndent()))
        assertEquals("request_001", status.cameraSwitch?.requestId)
        assertEquals(CameraSwitchState.FAILED, status.cameraSwitch?.state)
    }

    @Test
    fun slowCallUsesTheRemainingMonotonicBudget() = MockWebServer().use { server ->
        server.enqueue(MockResponse().setSocketPolicy(SocketPolicy.NO_RESPONSE))
        val url = ServerUrl.parse("http://127.0.0.1:${server.port}")
        val client = ApiClient(url, token = { "fixture" })
        val remaining = TimeUnit.MILLISECONDS.toNanos(200)
        var removed = false
        val scope = CameraCallScope({ remaining }, { call ->
            assertEquals(remaining, call.timeout().timeoutNanos())
            true
        }, { removed = true })
        assertThrows(InterruptedIOException::class.java) { client.camera(scope) }
        assertTrue(removed)
    }
}
