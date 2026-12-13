package dev.homewatch.ui

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import dev.homewatch.network.ApiClient
import dev.homewatch.network.ApiException
import dev.homewatch.network.CameraCallScope
import dev.homewatch.network.CameraInfo
import dev.homewatch.network.CameraMode
import dev.homewatch.network.CameraOption
import dev.homewatch.network.CameraSwitchState
import dev.homewatch.network.Event
import dev.homewatch.network.LiveStream
import dev.homewatch.network.ServerUrl
import dev.homewatch.network.Status
import java.io.Closeable
import java.io.IOException
import java.util.UUID
import java.util.concurrent.Executor
import java.util.concurrent.TimeUnit
import okhttp3.Call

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

interface CameraApi {
    fun camera(scope: CameraCallScope): CameraInfo
    fun cameraStatus(scope: CameraCallScope): Status
    fun switchCamera(scope: CameraCallScope, choice: String, requestId: String): Status
}

class ApiHomeWatchApi(private val client: ApiClient) : HomeWatchApi, CameraApi {
    override fun status(): Status = client.status()
    override fun setArmed(armed: Boolean): Status = client.setArmed(armed)
    override fun events(limit: Int, before: Long?): List<Event> = client.events(limit, before)
    override fun snapshot(eventId: Long): ByteArray = client.snapshot(eventId)
    override fun openLive(): LiveFrames = ClientLiveFrames(client.openLive())
    override fun camera(scope: CameraCallScope) = client.camera(scope)
    override fun cameraStatus(scope: CameraCallScope) = client.cameraStatus(scope)
    override fun switchCamera(scope: CameraCallScope, choice: String, requestId: String) =
        client.switchCamera(scope, choice, requestId)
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
    val camera: CameraPanel = CameraPanel(),
) {
    val cameraKind: CameraMode?
        get() = if (camera.info != null) camera.info.kind else status?.camera
}

enum class CameraMessage {
    SWITCHING, STILL_SWITCHING, UNCONFIRMED, BUSY, RESTARTED, COOLDOWN,
    OPEN_FAILED, NO_FRAME, SAVE_FAILED, TIMEOUT, REQUEST_FAILED,
}

data class CameraPanel(
    val info: CameraInfo? = null,
    val working: Boolean = false,
    val switching: Boolean = false,
    val message: CameraMessage? = null,
    val retryAfterS: Int? = null,
    val learning: Boolean = false,
)

private data class CameraRequest(val id: String, val choice: String, val instance: String)
private class CameraJob(
    val lifecycle: Long,
    val pairing: Long,
    val request: CameraRequest?,
    val deadline: Long,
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
    private val cameraWorker: Executor = worker,
    private val cameraClock: () -> Long = System::nanoTime,
    private val cameraPollPause: () -> Unit = { Thread.sleep(500) },
    private val cameraDeadlineNanos: Long = TimeUnit.SECONDS.toNanos(30),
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
    private val cameraLock = Any()
    private var cameraLifecycle = 0L
    private var cameraPairing = 0L
    private var cameraVersion = 0L
    private var statusRefreshSequence = 0L
    private var cameraJob: CameraJob? = null
    private var cameraCalls = mutableSetOf<Call>()
    private var pendingCamera: CameraRequest? = null
    private var lastCameraSwitchState: CameraSwitchState? = null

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
        invalidateCamera(pairingChanged = true)
        state = state.copy(pairingBusy = true, message = null, camera = CameraPanel())
        worker.execute {
            val candidate = SavedConnection(serverUrl, token)
            val candidateApi = apiFactory(serverUrl) { candidate.token }
            try {
                val status = candidateApi.status()
                credentialsStore.save(candidate)
                ui.execute {
                    invalidateCamera(pairingChanged = true)
                    onCredentialsReplaced()
                    api = candidateApi
                    pairingId = candidate.pairingId
                    state = HomeWatchState(screen = AppScreen.HOME, status = status)
                    if (visible) {
                        loadCamera()
                        startLive()
                    }
                }
            } catch (error: Exception) {
                ui.execute {
                    state = state.copy(pairingBusy = false, message = messageFor(error))
                }
            }
        }
    }

    fun refreshStatus() = refreshStatus(reloadOptions = true)

    private fun refreshStatus(reloadOptions: Boolean) {
        val currentApi = api ?: return
        val (sequence, cameraStamp) = synchronized(cameraLock) {
            ++statusRefreshSequence to cameraVersion.takeIf { cameraJob == null }
        }
        state = state.copy(statusLoading = true, message = null)
        worker.execute {
            try {
                val status = currentApi.status()
                ui.execute {
                    if (api === currentApi &&
                        synchronized(cameraLock) { statusRefreshSequence == sequence }) {
                        state = state.copy(status = status, statusLoading = false)
                        if (visible && !state.pairingBusy && cameraStamp != null &&
                            synchronized(cameraLock) { cameraVersion == cameraStamp }) {
                            val reload = reconcileCamera(status)
                            if (reload || (reloadOptions && state.camera.info != null) ||
                                (state.camera.info == null && status.cameraChoice != null)) {
                                loadCamera()
                            }
                        }
                    }
                }
            } catch (error: Exception) {
                ui.execute {
                    if (api === currentApi &&
                        synchronized(cameraLock) { statusRefreshSequence == sequence }) {
                        handleRequestError(error) { copy(statusLoading = false) }
                    }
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
        refreshStatus(reloadOptions = false)
        if (visible) {
            if (state.camera.info == null) loadCamera()
            startLive()
        }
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
        if (visible && state.screen == AppScreen.HOME && !state.armBusy) {
            refreshStatus(reloadOptions = false)
        }
    }

    fun onStart() {
        invalidateCamera()
        visible = true
        if (state.screen == AppScreen.HOME) {
            refreshStatus(reloadOptions = false)
            loadCamera()
            startLive()
        }
    }

    fun onStop() {
        visible = false
        invalidateCamera()
        stopLive()
    }

    private fun invalidateCamera(pairingChanged: Boolean = false) {
        val calls = synchronized(cameraLock) {
            cameraLifecycle += 1
            if (pairingChanged) cameraPairing += 1
            cameraVersion += 1
            cameraJob = null
            cameraCalls.also { cameraCalls = mutableSetOf() }
        }
        calls.forEach(Call::cancel)
        if (pairingChanged) pendingCamera = null
        lastCameraSwitchState = null
        state = state.copy(camera = state.camera.copy(working = false))
    }

    fun selectCamera(choice: String) {
        val panel = state.camera
        val info = panel.info ?: return
        if (!visible || panel.working || panel.switching ||
            info.options.none { it.choice == choice && it.available != false }) return
        val request = CameraRequest(UUID.randomUUID().toString(), choice, info.instanceId)
        startCameraJob(request, send = true)
    }

    private fun loadCamera() = startCameraJob(pendingCamera, send = false)

    private fun currentCameraJob(job: CameraJob): Boolean =
        cameraLifecycle == job.lifecycle && cameraPairing == job.pairing &&
            cameraJob === job && cameraJob?.request?.id == job.request?.id

    private fun startCameraJob(request: CameraRequest?, send: Boolean) {
        val transport = api as? CameraApi ?: return
        val job = synchronized(cameraLock) {
            if (cameraJob != null || !visible) return
            cameraVersion += 1
            CameraJob(cameraLifecycle, cameraPairing, request, cameraClock() + cameraDeadlineNanos)
                .also { cameraJob = it }
        }
        if (send) pendingCamera = request
        state = state.copy(camera = state.camera.copy(
            working = true,
            message = if (send) CameraMessage.SWITCHING else state.camera.message,
            retryAfterS = if (send) null else state.camera.retryAfterS,
        ))
        val scope = CameraCallScope(
            remainingNanos = { job.deadline - cameraClock() },
            authorize = { call ->
                synchronized(cameraLock) {
                    currentCameraJob(job) && cameraClock() < job.deadline && cameraCalls.add(call)
                }
            },
            finished = { call -> synchronized(cameraLock) { cameraCalls.remove(call) } },
        )
        cameraWorker.execute {
            var info: CameraInfo? = null
            var observed: Status? = null
            var failure: Exception? = null
            var rejected = false
            try {
                if (!send) info = transport.camera(scope)
                observed = if (send && request != null) {
                    try {
                        transport.switchCamera(scope, request.choice, request.id)
                    } catch (error: Exception) {
                        if (error is ApiException && error.statusCode in setOf(401, 404, 422, 429)) throw error
                        rejected = (error as? ApiException)?.statusCode == 409
                        transport.cameraStatus(scope)
                    }
                } else transport.cameraStatus(scope)
                while (request != null && observed?.instanceId == request.instance &&
                    observed.cameraSwitch?.requestId == request.id &&
                    observed.cameraSwitch.state == CameraSwitchState.SWITCHING &&
                    scope.remainingNanos() > 0 && synchronized(cameraLock) { currentCameraJob(job) }) {
                    cameraPollPause()
                    if (scope.remainingNanos() > 0) observed = transport.cameraStatus(scope)
                }
            } catch (error: Exception) {
                failure = error
            }
            ui.execute {
                synchronized(cameraLock) {
                    if (!currentCameraJob(job)) return@execute
                    cameraJob = null
                    cameraVersion += 1
                }
                finishCameraJob(info, observed, failure, scope.remainingNanos() <= 0, rejected)
            }
        }
    }

    private fun finishCameraJob(
        info: CameraInfo?, status: Status?, error: Exception?, expired: Boolean, rejected: Boolean,
    ) {
        val http = error as? ApiException
        val previousKind = state.camera.info?.kind
        var panel = state.camera.copy(working = false, info = info ?: state.camera.info)
        if (http?.statusCode == 401) {
            handleRequestError(http) { this }
            return
        }
        if (http?.statusCode == 404) {
            pendingCamera = null
            state = state.copy(camera = CameraPanel())
            return
        }
        if (http?.statusCode == 429 || http?.statusCode == 422) {
            pendingCamera = null
            panel = if (http.statusCode == 429) {
                panel.copy(message = CameraMessage.COOLDOWN, retryAfterS = http.retryAfterS)
            } else panel.copy(message = CameraMessage.REQUEST_FAILED)
        } else if (error != null && pendingCamera == null && panel.info != null) {
            panel = panel.copy(message = CameraMessage.REQUEST_FAILED)
        }
        state = state.copy(camera = panel)
        if (status != null && reconcileCamera(status, rejected, previousKind)) {
            loadCamera()
        } else if ((expired || error != null) && pendingCamera != null) {
            val feedback = when {
                rejected && status == null -> CameraMessage.BUSY
                state.camera.switching -> CameraMessage.STILL_SWITCHING
                else -> CameraMessage.UNCONFIRMED
            }
            state = state.copy(camera = state.camera.copy(message = feedback))
        }
    }

    private fun reconcileCamera(
        status: Status,
        rejected: Boolean = false,
        previousKind: CameraMode? = state.camera.info?.kind,
    ): Boolean {
        val panel = state.camera
        val info = panel.info ?: return false
        val request = pendingCamera
        val instance = status.instanceId
        if (instance != null && (instance != info.instanceId || request?.let { it.instance != instance } == true)) {
            pendingCamera = null
            lastCameraSwitchState = null
            state = state.copy(camera = CameraPanel(message = CameraMessage.RESTARTED))
            if (status.camera == null) stopLive()
            return true
        }
        val operation = status.cameraSwitch
        val operationState = operation?.state
        val recovered = lastCameraSwitchState == CameraSwitchState.FAILED && operationState == CameraSwitchState.IDLE
        lastCameraSwitchState = operationState
        val switching = operationState == CameraSwitchState.SWITCHING
        var message = panel.message
        if (request != null) {
            message = when {
                operation?.requestId == null && rejected -> CameraMessage.BUSY
                operation?.requestId == null -> CameraMessage.UNCONFIRMED
                operation.requestId != request.id -> CameraMessage.BUSY
                switching -> CameraMessage.STILL_SWITCHING
                operation.state == CameraSwitchState.FAILED -> cameraError(operation.error)
                else -> null
            }
            if ((rejected && operation?.requestId == null) ||
                (operation?.requestId != null && (operation.requestId != request.id || !switching))) {
                pendingCamera = null
            }
        }
        val choice = status.cameraChoice ?: info.choice
        val options = if (info.options.any { it.choice == choice }) info.options
            else info.options + CameraOption(choice, available = null)
        state = state.copy(camera = panel.copy(
            info = info.copy(choice = choice, options = options, kind = status.camera),
            switching = switching, message = message, learning = status.learning,
        ))
        if (status.camera == null) {
            stopLive()
        } else if (previousKind == null) {
            startLive()
        }
        return recovered
    }

    private fun cameraError(code: String?) = when (code) {
        "open_failed" -> CameraMessage.OPEN_FAILED
        "no_frame" -> CameraMessage.NO_FRAME
        "save_failed" -> CameraMessage.SAVE_FAILED
        "timeout" -> CameraMessage.TIMEOUT
        "busy" -> CameraMessage.BUSY
        else -> CameraMessage.REQUEST_FAILED
    }

    fun retryLive() {
        state = state.copy(message = null)
        if (visible && state.screen == AppScreen.HOME) startLive()
    }

    private fun startLive() {
        val currentApi = api ?: return
        if (!visible || state.screen != AppScreen.HOME || state.liveLoading || liveStream != null ||
            state.camera.info?.let { it.kind == null } == true) return
        val generation = ++liveGeneration
        state = state.copy(liveLoading = true, message = null)
        liveWorker.execute {
            var stream: LiveFrames? = null
            try {
                if (generation != liveGeneration || !visible || api !== currentApi) return@execute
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
            invalidateCamera(pairingChanged = true)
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
        invalidateCamera()
        stopLive()
    }
}
