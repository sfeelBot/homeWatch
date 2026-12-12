package dev.homewatch.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import dev.homewatch.network.ApiClient
import dev.homewatch.network.ApiException
import dev.homewatch.network.Event
import dev.homewatch.network.LiveStream
import dev.homewatch.network.ServerUrl
import dev.homewatch.network.Status
import java.io.Closeable
import java.io.IOException
import java.util.UUID
import java.util.concurrent.Executor

const val EVENT_PAGE_SIZE = 30

enum class AppScreen { PAIRING, HOME, EVENTS, EVENT_DETAIL }

enum class UiMessage {
    INVALID_URL,
    TOKEN_REQUIRED,
    BAD_TOKEN,
    PC_UNREACHABLE,
    TOO_MANY_STREAMS,
    INVALID_RESPONSE,
    REQUEST_FAILED,
}

class SavedConnection(
    val serverUrl: ServerUrl,
    val token: String,
    val pairingId: String = UUID.randomUUID().toString(),
)

interface CredentialsStore {
    fun load(): SavedConnection?
    fun save(connection: SavedConnection)
    fun clear()
}

interface LiveFrames : Closeable {
    fun nextFrame(): ByteArray?
}

interface HomeWatchApi {
    fun status(): Status
    fun setArmed(armed: Boolean): Status
    fun events(limit: Int, before: Long?): List<Event>
    fun snapshot(eventId: Long): ByteArray
    fun openLive(): LiveFrames
}

class ApiHomeWatchApi(private val client: ApiClient) : HomeWatchApi {
    override fun status(): Status = client.status()
    override fun setArmed(armed: Boolean): Status = client.setArmed(armed)
    override fun events(limit: Int, before: Long?): List<Event> = client.events(limit, before)
    override fun snapshot(eventId: Long): ByteArray = client.snapshot(eventId)
    override fun openLive(): LiveFrames = ClientLiveFrames(client.openLive())
}

private class ClientLiveFrames(private val stream: LiveStream) : LiveFrames {
    override fun nextFrame(): ByteArray? = stream.nextFrame()
    override fun close() = stream.close()
}

data class HomeWatchState(
    val screen: AppScreen = AppScreen.PAIRING,
    val pairingBusy: Boolean = false,
    val status: Status? = null,
    val statusLoading: Boolean = false,
    val armBusy: Boolean = false,
    val events: List<Event> = emptyList(),
    val eventsLoading: Boolean = false,
    val canLoadMoreEvents: Boolean = true,
    val selectedEvent: Event? = null,
    val snapshot: Bitmap? = null,
    val snapshotLoading: Boolean = false,
    val liveFrame: Bitmap? = null,
    val liveLoading: Boolean = false,
    val message: UiMessage? = null,
)

fun messageFor(error: Throwable): UiMessage = when {
    error is ApiException && error.statusCode == 401 -> UiMessage.BAD_TOKEN
    error is ApiException && error.statusCode == 429 -> UiMessage.TOO_MANY_STREAMS
    error is IOException -> UiMessage.PC_UNREACHABLE
    error is IllegalArgumentException -> UiMessage.INVALID_RESPONSE
    error is ApiException && error.message.orEmpty().contains("Invalid") -> UiMessage.INVALID_RESPONSE
    else -> UiMessage.REQUEST_FAILED
}

class HomeWatchController(
    private val credentialsStore: CredentialsStore,
    private val apiFactory: (ServerUrl, () -> String) -> HomeWatchApi,
    private val worker: Executor,
    private val liveWorker: Executor = worker,
    private val ui: Executor,
    private val allowEmulator: Boolean,
    private val onCredentialsReplaced: () -> Unit = {},
    private val onManualAccepted: () -> Unit = {},
    private val manualWrite: (String, () -> Status) -> Status = { _, write -> write() },
    private val imageDecoder: (ByteArray) -> Bitmap? = { bytes ->
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
    },
) {
    private var pairingId: String? = null
    private var api: HomeWatchApi? = credentialsStore.load()?.let { saved ->
        pairingId = saved.pairingId
        apiFactory(saved.serverUrl) { saved.token }
    }
    @Volatile
    private var visible = false
    private var closed = false
    @Volatile
    private var liveGeneration = 0L
    @Volatile
    private var snapshotGeneration = 0L

    @Volatile
    private var liveStream: LiveFrames? = null

    var state by mutableStateOf(
        HomeWatchState(screen = if (api == null) AppScreen.PAIRING else AppScreen.HOME),
    )
        private set

    fun pair(rawUrl: String, token: String) {
        if (token.isBlank()) {
            state = state.copy(message = UiMessage.TOKEN_REQUIRED)
            return
        }
        val serverUrl = try {
            ServerUrl.parse(rawUrl, allowEmulator)
        } catch (_: IllegalArgumentException) {
            state = state.copy(message = UiMessage.INVALID_URL)
            return
        }
        state = state.copy(pairingBusy = true, message = null)
        worker.execute {
            val candidate = SavedConnection(serverUrl, token)
            val candidateApi = apiFactory(serverUrl) { candidate.token }
            try {
                val status = candidateApi.status()
                credentialsStore.save(candidate)
                ui.execute {
                    onCredentialsReplaced()
                    api = candidateApi
                    pairingId = candidate.pairingId
                    state = HomeWatchState(screen = AppScreen.HOME, status = status)
                    if (visible) startLive()
                }
            } catch (error: Exception) {
                ui.execute {
                    state = state.copy(pairingBusy = false, message = messageFor(error))
                }
            }
        }
    }

    fun refreshStatus() {
        val currentApi = api ?: return
        state = state.copy(statusLoading = true, message = null)
        worker.execute {
            try {
                val status = currentApi.status()
                ui.execute {
                    if (api === currentApi) state = state.copy(status = status, statusLoading = false)
                }
            } catch (error: Exception) {
                ui.execute {
                    if (api === currentApi) handleRequestError(error) { copy(statusLoading = false) }
                }
            }
        }
    }

    fun setArmed(armed: Boolean) {
        val currentApi = api ?: return
        val expectedPair = pairingId ?: return
        if (state.armBusy) return
        try {
            onManualAccepted()
        } catch (error: Exception) {
            state = state.copy(message = messageFor(error))
            return
        }
        state = state.copy(armBusy = true, message = null)
        worker.execute {
            try {
                val status = manualWrite(expectedPair) { currentApi.setArmed(armed) }
                ui.execute {
                    if (api === currentApi) state = state.copy(status = status, armBusy = false)
                }
            } catch (error: Exception) {
                ui.execute {
                    if (api === currentApi) handleRequestError(error) { copy(armBusy = false) }
                }
            }
        }
    }

    fun showHome() {
        snapshotGeneration += 1
        state = state.copy(screen = AppScreen.HOME, selectedEvent = null, snapshot = null, message = null)
        refreshStatus()
        if (visible) startLive()
    }

    fun showEvents() {
        snapshotGeneration += 1
        stopLive()
        val shouldLoad = state.events.isEmpty()
        state = state.copy(screen = AppScreen.EVENTS, selectedEvent = null, snapshot = null, message = null)
        if (shouldLoad) loadEvents(reset = true)
    }

    fun loadMoreEvents() {
        if (state.canLoadMoreEvents) loadEvents(reset = false)
    }

    fun refreshEvents() = loadEvents(reset = true)

    private fun loadEvents(reset: Boolean) {
        val currentApi = api ?: return
        if (state.eventsLoading) return
        val before = if (reset) null else state.events.lastOrNull()?.id ?: return
        state = state.copy(eventsLoading = true, message = null)
        worker.execute {
            try {
                val page = currentApi.events(EVENT_PAGE_SIZE, before)
                ui.execute {
                    if (api !== currentApi) return@execute
                    val items = if (reset) page else (state.events + page).distinctBy(Event::id)
                    state = state.copy(
                        events = items,
                        eventsLoading = false,
                        canLoadMoreEvents = page.size == EVENT_PAGE_SIZE,
                    )
                }
            } catch (error: Exception) {
                ui.execute {
                    if (api === currentApi) handleRequestError(error) { copy(eventsLoading = false) }
                }
            }
        }
    }

    fun showEvent(event: Event) {
        val generation = ++snapshotGeneration
        stopLive()
        state = state.copy(
            screen = AppScreen.EVENT_DETAIL,
            selectedEvent = event,
            snapshot = null,
            snapshotLoading = event.hasSnapshot,
            message = null,
        )
        if (!event.hasSnapshot) return
        val currentApi = api ?: return
        worker.execute {
            try {
                val bytes = currentApi.snapshot(event.id)
                if (generation != snapshotGeneration || api !== currentApi) return@execute
                val bitmap = imageDecoder(bytes)
                    ?: throw IllegalArgumentException("Invalid snapshot image")
                ui.execute {
                    if (generation == snapshotGeneration && api === currentApi) {
                        state = state.copy(snapshot = bitmap, snapshotLoading = false)
                    }
                }
            } catch (error: Exception) {
                ui.execute {
                    if (generation == snapshotGeneration && api === currentApi) {
                        handleRequestError(error) { copy(snapshotLoading = false) }
                    }
                }
            }
        }
    }

    fun backFromDetail() {
        snapshotGeneration += 1
        state = state.copy(screen = AppScreen.EVENTS, selectedEvent = null, snapshot = null, message = null)
    }

    fun onAutomationResult() {
        if (visible && state.screen == AppScreen.HOME && !state.armBusy) refreshStatus()
    }

    fun onStart() {
        visible = true
        if (state.screen == AppScreen.HOME) {
            refreshStatus()
            startLive()
        }
    }

    fun onStop() {
        visible = false
        stopLive()
    }

    fun retryLive() {
        state = state.copy(message = null)
        if (visible && state.screen == AppScreen.HOME) startLive()
    }

    private fun startLive() {
        val currentApi = api ?: return
        if (!visible || state.screen != AppScreen.HOME || state.liveLoading || liveStream != null) return
        val generation = ++liveGeneration
        state = state.copy(liveLoading = true, message = null)
        liveWorker.execute {
            var stream: LiveFrames? = null
            try {
                stream = currentApi.openLive()
                if (generation != liveGeneration || !visible || api !== currentApi) return@execute
                liveStream = stream
                while (generation == liveGeneration && visible) {
                    val bytes = stream.nextFrame() ?: break
                    val frame = BitmapFactory.decodeByteArray(bytes, 0, bytes.size)
                        ?: throw IllegalArgumentException("Invalid live frame")
                    ui.execute {
                        if (generation == liveGeneration && api === currentApi) {
                            state = state.copy(liveFrame = frame, liveLoading = false, message = null)
                        }
                    }
                }
            } catch (error: Exception) {
                ui.execute {
                    if (generation == liveGeneration && api === currentApi) {
                        handleRequestError(error) { copy(liveLoading = false, liveFrame = null) }
                    }
                }
            } finally {
                stream?.close()
                if (liveStream === stream) liveStream = null
                ui.execute {
                    if (generation == liveGeneration) state = state.copy(liveLoading = false)
                }
            }
        }
    }

    private fun stopLive() {
        liveGeneration += 1
        liveStream?.close()
        liveStream = null
        state = state.copy(liveLoading = false, liveFrame = null)
    }

    private fun handleRequestError(
        error: Exception,
        update: HomeWatchState.() -> HomeWatchState,
    ) {
        val message = messageFor(error)
        if (message == UiMessage.BAD_TOKEN) {
            stopLive()
            credentialsStore.clear()
            api = null
            pairingId = null
            state = HomeWatchState(screen = AppScreen.PAIRING, message = message)
        } else {
            state = state.update().copy(message = message)
        }
    }

    fun close() {
        if (closed) return
        closed = true
        visible = false
        stopLive()
    }
}
