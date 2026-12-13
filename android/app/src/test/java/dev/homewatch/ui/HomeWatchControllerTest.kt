package dev.homewatch.ui

import dev.homewatch.network.ApiException
import dev.homewatch.network.ApiState
import dev.homewatch.network.CameraMode
import dev.homewatch.network.Event
import dev.homewatch.network.EventKind
import dev.homewatch.network.EventSource
import dev.homewatch.network.MicMode
import dev.homewatch.network.ServerUrl
import dev.homewatch.network.Status
import java.io.IOException
import java.time.Instant
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class HomeWatchControllerTest {
    @Test
    fun pairingValidatesOnWorkerBeforeSavingCredentials() {
        val worker = QueuedExecutor()
        val credentials = FakeCredentialsStore()
        val api = FakeHomeWatchApi()
        val controller = controller(credentials, api, worker)

        controller.pair("http://100.64.1.2/", "secret")

        assertTrue(controller.state.pairingBusy)
        assertEquals(0, api.statusCalls)
        assertNull(credentials.saved)

        worker.runNext()

        assertEquals(1, api.statusCalls)
        assertEquals(AppScreen.HOME, controller.state.screen)
        assertEquals("http://100.64.1.2:8790", credentials.saved?.serverUrl?.value)
        assertEquals("secret", credentials.saved?.token)
        assertEquals(api.statusValue, controller.state.status)
    }

    @Test
    fun invalidPairingUrlNeverCreatesAClientOrSavesASecret() {
        val worker = QueuedExecutor()
        val credentials = FakeCredentialsStore()
        var factoryCalls = 0
        val controller = HomeWatchController(
            credentialsStore = credentials,
            apiFactory = { _, _ ->
                factoryCalls += 1
                FakeHomeWatchApi()
            },
            worker = worker,
            ui = DirectExecutor,
            allowEmulator = false,
        )

        controller.pair("http://192.168.0.10", "secret")

        assertEquals(UiMessage.INVALID_URL, controller.state.message)
        assertEquals(0, factoryCalls)
        assertNull(credentials.saved)
        assertTrue(worker.tasks.isEmpty())
    }

    @Test
    fun pairingReportsBadTokenAndUnreachablePcSeparately() {
        val badTokenWorker = QueuedExecutor()
        val badToken = controller(
            FakeCredentialsStore(),
            FakeHomeWatchApi(statusError = ApiException(401, "unauthorized")),
            badTokenWorker,
        )
        badToken.pair("http://127.0.0.1", "wrong")
        badTokenWorker.runNext()
        assertEquals(UiMessage.BAD_TOKEN, badToken.state.message)

        val unreachableWorker = QueuedExecutor()
        val unreachable = controller(
            FakeCredentialsStore(),
            FakeHomeWatchApi(statusError = IOException("offline")),
            unreachableWorker,
        )
        unreachable.pair("http://127.0.0.1", "token")
        unreachableWorker.runNext()
        assertEquals(UiMessage.PC_UNREACHABLE, unreachable.state.message)
    }

    @Test
    fun eventPagingUsesTheLastIdAndStopsAfterAShortPage() {
        val worker = QueuedExecutor()
        val api = FakeHomeWatchApi().apply {
            eventPages += List(EVENT_PAGE_SIZE) { index -> event(100L - index) }
            eventPages += listOf(event(70), event(69))
        }
        val controller = controller(FakeCredentialsStore(), api, worker)
        controller.pair("http://127.0.0.1", "token")
        worker.runNext()

        controller.showEvents()
        worker.runNext()
        controller.loadMoreEvents()
        worker.runNext()

        assertEquals(listOf(null, 71L), api.eventBefores)
        assertEquals(32, controller.state.events.size)
        assertFalse(controller.state.canLoadMoreEvents)
    }

    @Test
    fun httpErrorsMapToKoreanUiRecoveryMessages() {
        assertEquals(UiMessage.BAD_TOKEN, messageFor(ApiException(401, "bad token")))
        assertEquals(UiMessage.TOO_MANY_STREAMS, messageFor(ApiException(429, "busy")))
        assertEquals(UiMessage.PC_UNREACHABLE, messageFor(IOException("offline")))
    }

    @Test
    fun aLateSnapshotFailureDoesNotOverwriteANewerEvent() {
        val worker = QueuedExecutor()
        val api = FakeHomeWatchApi()
        val controller = HomeWatchController(
            credentialsStore = FakeCredentialsStore(),
            apiFactory = { _, _ -> api },
            worker = worker,
            ui = DirectExecutor,
            allowEmulator = false,
            imageDecoder = { null },
        )
        controller.pair("http://127.0.0.1", "token")
        worker.runNext()

        controller.showEvent(event(2))
        controller.showEvent(event(1).copy(hasSnapshot = false))
        worker.runNext()

        assertEquals(1L, controller.state.selectedEvent?.id)
        assertNull(controller.state.message)
    }

    @Test
    fun aLate401FromTheOldConnectionDoesNotEraseANewPairing() {
        val worker = QueuedExecutor()
        val oldApi = FakeHomeWatchApi(
            statusError = ApiException(401, "old token"),
            liveError = ApiException(401, "old token"),
        )
        val newApi = FakeHomeWatchApi()
        val credentials = FakeCredentialsStore(
            SavedConnection(ServerUrl.parse("http://127.0.0.1"), "old"),
        )
        val controller = HomeWatchController(
            credentialsStore = credentials,
            apiFactory = { _, token -> if (token() == "old") oldApi else newApi },
            worker = worker,
            ui = DirectExecutor,
            allowEmulator = false,
        )
        controller.onStart()
        controller.refreshStatus()
        worker.runLast() // Deliver the newest refresh and leave the older one in flight.
        assertEquals(AppScreen.PAIRING, controller.state.screen)

        controller.pair("http://127.0.0.1", "new")
        worker.runLast()
        worker.runNext()
        worker.runNext()

        assertEquals(AppScreen.HOME, controller.state.screen)
        assertEquals("new", credentials.saved?.token)
    }

    @Test
    fun onStopClosesAnOpenLiveStream() {
        val opened = CountDownLatch(1)
        val closed = CountDownLatch(1)
        val stream = BlockingLiveFrames(opened, closed)
        val api = FakeHomeWatchApi(liveFrames = stream)
        val credentials = FakeCredentialsStore(
            SavedConnection(ServerUrl.parse("http://127.0.0.1"), "token"),
        )
        val executor = Executors.newSingleThreadExecutor()
        val controller = HomeWatchController(
            credentialsStore = credentials,
            apiFactory = { _, _ -> api },
            worker = executor,
            ui = DirectExecutor,
            allowEmulator = false,
        )

        try {
            controller.onStart()
            assertTrue(opened.await(2, TimeUnit.SECONDS))

            controller.onStop()

            assertTrue(closed.await(2, TimeUnit.SECONDS))
        } finally {
            controller.close()
            executor.shutdownNow()
        }
    }

    @Test
    fun liveStreamWorkIsIsolatedFromOrdinaryRequests() {
        val requestWorker = QueuedExecutor()
        val liveWorker = QueuedExecutor()
        val credentials = FakeCredentialsStore(
            SavedConnection(ServerUrl.parse("http://127.0.0.1"), "token"),
        )
        val controller = HomeWatchController(
            credentialsStore = credentials,
            apiFactory = { _, _ -> FakeHomeWatchApi() },
            worker = requestWorker,
            liveWorker = liveWorker,
            ui = DirectExecutor,
            allowEmulator = false,
        )

        controller.onStart()

        assertEquals(1, requestWorker.tasks.size)
        assertEquals(1, liveWorker.tasks.size)
    }

    @Test
    fun replacingCredentialsInvalidatesTheExistingAlertService() {
        val worker = QueuedExecutor()
        var replacements = 0
        val controller = HomeWatchController(
            credentialsStore = FakeCredentialsStore(),
            apiFactory = { _, _ -> FakeHomeWatchApi() },
            worker = worker,
            ui = DirectExecutor,
            allowEmulator = false,
            onCredentialsReplaced = { replacements += 1 },
        )

        controller.pair("http://127.0.0.1", "new-token")
        worker.runNext()

        assertEquals(1, replacements)
    }

    private fun controller(
        credentials: FakeCredentialsStore,
        api: FakeHomeWatchApi,
        worker: Executor,
    ) = HomeWatchController(
        credentialsStore = credentials,
        apiFactory = { _, _ -> api },
        worker = worker,
        ui = DirectExecutor,
        allowEmulator = false,
    )
}

private object DirectExecutor : Executor {
    override fun execute(command: Runnable) = command.run()
}

private class QueuedExecutor : Executor {
    val tasks = ArrayDeque<Runnable>()

    override fun execute(command: Runnable) {
        tasks += command
    }

    fun runNext() = tasks.removeFirst().run()
    fun runLast() = tasks.removeLast().run()
}

private class FakeCredentialsStore(
    private val loaded: SavedConnection? = null,
) : CredentialsStore {
    var saved: SavedConnection? = null

    override fun load(): SavedConnection? = loaded

    override fun save(connection: SavedConnection) {
        saved = connection
    }

    override fun clear() {
        saved = null
    }
}

private class FakeHomeWatchApi(
    private val statusError: Exception? = null,
    private val liveFrames: LiveFrames = EmptyLiveFrames,
    private val liveError: Exception? = null,
) : HomeWatchApi {
    val statusValue = Status(CameraMode.DEPTH, MicMode.ON, true, 12.5, ApiState.UP)
    var statusCalls = 0
    val eventPages = ArrayDeque<List<Event>>()
    val eventBefores = mutableListOf<Long?>()

    override fun status(): Status {
        statusCalls += 1
        statusError?.let { throw it }
        return statusValue
    }

    override fun setArmed(armed: Boolean): Status = statusValue.copy(armed = armed)

    override fun events(limit: Int, before: Long?): List<Event> {
        eventBefores += before
        return eventPages.removeFirst()
    }

    override fun snapshot(eventId: Long): ByteArray = byteArrayOf()

    override fun openLive(): LiveFrames {
        liveError?.let { throw it }
        return liveFrames
    }
}

private object EmptyLiveFrames : LiveFrames {
    override fun nextFrame(): ByteArray? = null
    override fun close() = Unit
}

private class BlockingLiveFrames(
    private val opened: CountDownLatch,
    private val closed: CountDownLatch,
) : LiveFrames {
    @Volatile
    private var isClosed = false

    override fun nextFrame(): ByteArray? {
        opened.countDown()
        while (!isClosed) Thread.onSpinWait()
        return null
    }

    override fun close() {
        isClosed = true
        closed.countDown()
    }
}

private fun event(id: Long) = Event(
    id = id,
    timestamp = Instant.parse("2026-12-10T01:02:03Z"),
    kind = EventKind.PERSON,
    source = EventSource.DEPTH,
    detail = emptyMap(),
    hasSnapshot = true,
)
