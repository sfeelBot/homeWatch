package dev.homewatch.ui

import dev.homewatch.network.ApiClient
import dev.homewatch.network.ApiJson
import dev.homewatch.network.ApiState
import dev.homewatch.network.CameraCallScope
import dev.homewatch.network.ServerUrl
import dev.homewatch.network.Status
import java.util.concurrent.Executor
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import okhttp3.Call
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okhttp3.mockwebserver.SocketPolicy
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CameraControllerTest {
    @Test
    fun stopBeforeAuthorizationPreventsPostAndHeldCallbackIsIgnoredAfterResume() =
        MockWebServer().use { server ->
            val rig = Rig(server)
            rig.load()
            rig.beforeAuthorize = { rig.controller.onStop() }
            rig.controller.selectCamera("webcam:0")
            rig.camera.runNext()
            rig.controller.onStart()
            // The same pending id and pairing survive stop/start. The old callback was queued.
            rig.ui.runNext()
            assertTrue(rig.controller.state.camera.working)
            assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))
            rig.controller.close()
        }

    @Test
    fun repairingBeforeAuthorizationPreventsStalePost() = MockWebServer().use { server ->
        val rig = Rig(server)
        rig.load()
        rig.beforeAuthorize = { rig.controller.pair(rig.url.value, "replacement") }
        rig.controller.selectCamera("webcam:0")
        rig.camera.runNext()
        rig.ui.runAll()
        assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))
        assertNull(rig.controller.state.camera.info)
        assertTrue(rig.controller.state.camera.working) // The new pairing has its own fetch.
        rig.controller.close()
    }

    @Test
    fun stopAfterAuthorizationCancelsTheCallAndDiscardsItsCallback() = MockWebServer().use { server ->
        val rig = Rig(server)
        rig.load()
        var registered: Call? = null
        rig.afterAuthorize = { call ->
            registered = call
            rig.controller.onStop()
        }
        rig.controller.selectCamera("webcam:0")
        rig.camera.runNext()
        assertTrue(requireNotNull(registered).isCanceled())
        rig.ui.runAll()
        assertEquals("auto", rig.controller.state.camera.info?.choice)
        assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))
        rig.controller.close()
    }

    @Test
    fun lostPostResponseReconcilesByRequestIdWithoutRetryingOrOverwritingArm() =
        MockWebServer().use { server ->
            val rig = Rig(server)
            rig.load()
            var id: String? = null
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse =
                    if (request.method == "POST") {
                        id = JSONObject(request.body.readUtf8()).getString("request_id")
                        MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST)
                    } else response(status(id, "done"))
            }
            rig.controller.selectCamera("webcam:0")
            rig.camera.runNext()
            rig.controller.setArmed(false)
            rig.ui.runLast()
            rig.ui.runAll()
            assertNotNull(id)
            assertEquals("webcam:0", rig.controller.state.camera.info?.choice)
            assertEquals(false, rig.controller.state.status?.armed)
            assertEquals("POST", server.takeRequest(1, TimeUnit.SECONDS)?.method)
            assertEquals("/api/status", server.takeRequest(1, TimeUnit.SECONDS)?.path)
            assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))
            rig.controller.close()
        }

    @Test
    fun cooldownIsCameraSpecificAndAnOlderServerHidesTheCard() = MockWebServer().use { server ->
        val rig = Rig(server)
        rig.load()
        server.enqueue(MockResponse().setResponseCode(429).setHeader("Retry-After", "4")
            .setBody("""{"error":"cooldown","retry_after_s":4}"""))
        rig.controller.selectCamera("webcam:0")
        rig.camera.runNext()
        rig.ui.runAll()
        assertEquals(CameraMessage.COOLDOWN, rig.controller.state.camera.message)
        assertEquals(4, rig.controller.state.camera.retryAfterS)
        assertNull(rig.controller.state.message)
        rig.controller.onStop()
        server.enqueue(MockResponse().setResponseCode(404))
        rig.controller.onStart()
        rig.camera.runNext()
        rig.ui.runAll()
        assertNull(rig.controller.state.camera.info)
        rig.controller.close()
    }

    @Test
    fun requestTimeCountsTowardDeadlineAndOrdinaryStatusFinishesTheOperation() =
        MockWebServer().use { server ->
            val rig = Rig(server)
            rig.load()
            var id: String? = null
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    id = JSONObject(request.body.readUtf8()).getString("request_id")
                    return response(status(id, "switching"))
                }
            }
            rig.afterResponse = { rig.nanos = TimeUnit.SECONDS.toNanos(30) }
            rig.controller.selectCamera("webcam:0")
            rig.camera.runNext()
            rig.ui.runAll()
            assertEquals(CameraMessage.STILL_SWITCHING, rig.controller.state.camera.message)
            assertEquals("POST", server.takeRequest(1, TimeUnit.SECONDS)?.method)
            assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))
            rig.status = ApiJson.parseStatus(JSONObject(status(id, "done")))
            rig.controller.refreshStatus()
            rig.ui.runAll()
            assertEquals("webcam:0", rig.controller.state.camera.info?.choice)
            assertNull(rig.controller.state.camera.message)
            rig.controller.close()
        }

    @Test
    fun totalSwitchFailureInvalidatesLivePreviewAndRecoveryReopensIt() = MockWebServer().use { server ->
        val live = Queue()
        val rig = Rig(server, live)
        try {
            rig.status = ApiJson.parseStatus(JSONObject(status(null, "idle")))
            rig.load()
            assertTrue(rig.controller.state.liveLoading)
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    val id = JSONObject(request.body.readUtf8()).getString("request_id")
                    val failed = JSONObject(status(id, "failed"))
                        .put("camera", JSONObject.NULL)
                    failed.getJSONObject("camera_switch").put("error", "open_failed")
                    return response(failed.toString())
                }
            }
            rig.controller.selectCamera("webcam:0")
            rig.camera.runNext()
            rig.ui.runAll()

            assertNull(rig.controller.state.camera.info?.kind)
            assertNull(rig.controller.state.cameraKind)
            assertEquals(CameraMessage.OPEN_FAILED, rig.controller.state.camera.message)
            assertEquals(false, rig.controller.state.liveLoading)
            assertNull(rig.controller.state.liveFrame)

            rig.controller.onStop()
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse =
                    if (request.path == "/api/camera") {
                        response("""{"choice":"webcam:0","kind":"rgb","instance_id":"pid",
                            "options":[{"choice":"webcam:0","available":null}]}""")
                    } else response(status("other-request", "done"))
            }
            rig.controller.onStart()
            rig.camera.runNext()
            rig.ui.runAll()
            assertTrue(rig.controller.state.liveLoading)
        } finally {
            rig.controller.close()
            live.runAll()
            rig.ui.runAll()
        }
    }

    @Test
    fun olderStatusCannotRestoreSwitchingAfterNewerStatusReportsDone() = MockWebServer().use { server ->
        val rig = Rig(server)
        try {
            rig.load()
            rig.status = ApiJson.parseStatus(JSONObject(status("request-1", "switching")))
            rig.controller.refreshStatus()
            rig.status = ApiJson.parseStatus(JSONObject(status("request-1", "done")))
            rig.controller.refreshStatus()

            rig.ui.runLast()
            assertEquals("webcam:0", rig.controller.state.camera.info?.choice)
            rig.ui.runNext()

            assertEquals("webcam:0", rig.controller.state.camera.info?.choice)
            assertEquals(false, rig.controller.state.camera.switching)
        } finally {
            rig.controller.close()
        }
    }

    @Test
    fun explicitRefreshReloadsAvailabilityForAnAlreadyLoadedCard() = MockWebServer().use { server ->
        val rig = Rig(server)
        try {
            rig.load()
            assertEquals(false, rig.controller.state.camera.info?.options
                ?.single { it.choice == "realsense" }?.available)
            rig.enqueueAvailableRealSense()
            rig.controller.refreshStatus()
            rig.ui.runAll()
            rig.camera.runAll()
            rig.ui.runAll()
            assertEquals(true, rig.controller.state.camera.info?.options
                ?.single { it.choice == "realsense" }?.available)
            assertEquals("/api/camera", server.takeRequest(1, TimeUnit.SECONDS)?.path)
        } finally {
            rig.controller.close()
        }
    }

    @Test
    fun ordinaryStatusReloadsAvailabilityWhenCameraFailureReturnsToIdle() =
        MockWebServer().use { server ->
            val rig = Rig(server)
            try {
                rig.load()
                rig.status = ApiJson.parseStatus(JSONObject(status("failed-request", "failed")))
                rig.controller.onAutomationResult()
                rig.ui.runAll()
                assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))

                rig.enqueueAvailableRealSense()
                rig.status = ApiJson.parseStatus(JSONObject(status(null, "idle")))
                rig.controller.onAutomationResult()
                rig.ui.runAll()
                rig.camera.runAll()
                rig.ui.runAll()
                assertEquals(true, rig.controller.state.camera.info?.options
                    ?.single { it.choice == "realsense" }?.available)
                assertEquals("/api/camera", server.takeRequest(1, TimeUnit.SECONDS)?.path)
            } finally {
                rig.controller.close()
            }
        }

    @Test
    fun restartingServerReloadsOptionsAndDiscardsTheOldOperation() = MockWebServer().use { server ->
        val rig = Rig(server)
        rig.load()
        server.enqueue(response(status("different-request", "switching", instance = "new-process")))
        server.enqueue(response("""{"choice":"auto","kind":"depth","instance_id":"new-process",
            "options":[{"choice":"auto","available":null}]}"""))
        server.enqueue(response(status(null, "idle", instance = "new-process")))
        rig.controller.selectCamera("webcam:0")
        rig.camera.runNext()
        rig.ui.runAll()
        rig.camera.runNext()
        rig.ui.runAll()
        assertEquals("new-process", rig.controller.state.camera.info?.instanceId)
        assertEquals(CameraMessage.RESTARTED, rig.controller.state.camera.message)
        assertEquals("POST", server.takeRequest(1, TimeUnit.SECONDS)?.method)
        assertEquals("/api/camera", server.takeRequest(1, TimeUnit.SECONDS)?.path)
        assertEquals("/api/status", server.takeRequest(1, TimeUnit.SECONDS)?.path)
        rig.controller.close()
    }

    @Test
    fun overlappingRequestDoesNotAdoptAnIdenticalTargetWithAnotherId() = MockWebServer().use { server ->
        val rig = Rig(server)
        rig.load()
        server.enqueue(MockResponse().setResponseCode(409).setBody("""{"error":"busy"}"""))
        server.enqueue(response(status("different-request", "switching")))
        rig.controller.selectCamera("webcam:0")
        rig.camera.runNext()
        rig.ui.runAll()
        assertEquals(CameraMessage.BUSY, rig.controller.state.camera.message)
        assertEquals("POST", server.takeRequest(1, TimeUnit.SECONDS)?.method)
        assertEquals("/api/status", server.takeRequest(1, TimeUnit.SECONDS)?.path)
        assertNull(server.takeRequest(100, TimeUnit.MILLISECONDS))
        rig.controller.close()
    }

    @Test
    fun cancellationAfterServerReceivesPostDiscardsItsResult() = MockWebServer().use { server ->
        val rig = Rig(server)
        rig.load()
        val accepted = CountDownLatch(1)
        val respond = CountDownLatch(1)
        var call: Call? = null
        rig.afterAuthorize = { call = it }
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val id = JSONObject(request.body.readUtf8()).getString("request_id")
                accepted.countDown()
                respond.await(3, TimeUnit.SECONDS)
                return response(status(id, "done"))
            }
        }
        rig.controller.selectCamera("webcam:0")
        val worker = Thread(rig.camera::runNext).apply { start() }
        try {
            assertTrue(accepted.await(1, TimeUnit.SECONDS))
            rig.controller.onStop()
            assertTrue(requireNotNull(call).isCanceled())
        } finally {
            respond.countDown()
            worker.join(2000)
        }
        rig.ui.runAll()
        assertEquals("auto", rig.controller.state.camera.info?.choice)
        rig.controller.close()
    }

    private class Rig(private val server: MockWebServer, live: Executor = Executor(Runnable::run)) {
        val url = ServerUrl.parse("http://127.0.0.1:${server.port}")
        val camera = Queue()
        val ui = Queue()
        var beforeAuthorize: () -> Unit = {}
        var afterAuthorize: (Call) -> Unit = {}
        var afterResponse: () -> Unit = {}
        var nanos = 0L
        var status = Status(null, null, true, 0.0, ApiState.UP)
        private val real = ApiHomeWatchApi(ApiClient(url, token = { "fixture" }))
        private val transport = object : HomeWatchApi by real, CameraApi by real {
            override fun status() = this@Rig.status
            override fun setArmed(armed: Boolean) = status().copy(armed = armed)
            override fun openLive() = object : LiveFrames {
                override fun nextFrame(): ByteArray? = null
                override fun close() = Unit
            }
            override fun switchCamera(scope: CameraCallScope, choice: String, requestId: String): Status =
                real.switchCamera(CameraCallScope(scope.remainingNanos, { call ->
                    beforeAuthorize()
                    scope.authorize(call).also { if (it) afterAuthorize(call) }
                }, scope.finished), choice, requestId).also { afterResponse() }
        }
        val controller = HomeWatchController(
            credentialsStore = object : CredentialsStore {
                override fun load() = SavedConnection(url, "fixture")
                override fun save(connection: SavedConnection) = Unit
                override fun clear() = Unit
            },
            apiFactory = { _, _ -> transport },
            worker = Executor(Runnable::run),
            liveWorker = live,
            cameraWorker = camera,
            ui = ui,
            allowEmulator = false,
            cameraClock = { nanos },
        )

        fun load() {
            server.enqueue(response("""{"choice":"auto","kind":"depth","instance_id":"pid",
                 "options":[{"choice":"auto","available":null},{"choice":"webcam:0","available":null},
                     {"choice":"realsense","available":false}]}"""))
            server.enqueue(response(status(null, "idle")))
            controller.onStart()
            camera.runNext()
            ui.runAll()
            assertEquals("/api/camera", server.takeRequest(1, TimeUnit.SECONDS)?.path)
            assertEquals("/api/status", server.takeRequest(1, TimeUnit.SECONDS)?.path)
        }

        fun enqueueAvailableRealSense() {
            server.enqueue(response("""{"choice":"auto","kind":"depth","instance_id":"pid",
                "options":[{"choice":"auto","available":null},{"choice":"webcam:0","available":null},
                    {"choice":"realsense","available":true}]}"""))
            server.enqueue(response(status(null, "idle")))
        }
    }

    private class Queue : Executor {
        private val tasks = ArrayDeque<Runnable>()
        override fun execute(command: Runnable) { tasks.add(command) }
        fun runNext() = tasks.removeFirst().run()
        fun runLast() = tasks.removeLast().run()
        fun runAll() { while (tasks.isNotEmpty()) runNext() }
    }

    companion object {
        private fun response(body: String) = MockResponse().setBody(body)

        private fun status(id: String?, state: String, instance: String = "pid"): String {
            val done = state == "done"
            return """{"camera":"${if (done) "rgb" else "depth"}","mic":null,"armed":true,
                "fps":6,"api":"up","instance_id":"$instance","arm_rev":0,
                "camera_choice":"${if (done) "webcam:0" else "auto"}",
                "camera_switch":{"request_id":${id?.let { JSONObject.quote(it) } ?: "null"},
                    "target":"webcam:0","state":"$state","error":null}}"""
        }
    }
}
