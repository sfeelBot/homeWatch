package dev.homewatch.geofence

import android.Manifest.permission
import android.annotation.SuppressLint
import android.app.PendingIntent
import android.app.job.JobInfo
import android.app.job.JobScheduler
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationManager
import android.os.Build
import android.os.PersistableBundle
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import androidx.core.content.ContextCompat
import dev.homewatch.network.ApiClient
import dev.homewatch.network.ApiException
import dev.homewatch.network.Lease
import dev.homewatch.network.Status
import dev.homewatch.security.AndroidCredentialsStore
import dev.homewatch.ui.CredentialsStore
import dev.homewatch.ui.SavedConnection
import java.io.IOException
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import okhttp3.Call

internal data class GeofenceView(
    val state: AutomationState,
    val homeSet: Boolean,
    val precise: Boolean,
    val background: Boolean,
    val locationEnabled: Boolean,
    val batteryRestricted: Boolean,
)

internal class GeofenceManager private constructor(private val context: Context) {
    private val locations = context.getSystemService(LocationManager::class.java)
    private val location = GeofenceLocation(locations, ContextCompat.getMainExecutor(context))
    private val scheduler = context.getSystemService(JobScheduler::class.java)
    private val registration = context.getSharedPreferences("geofence_registration", Context.MODE_PRIVATE)
    private val store = GeofenceStore(context)
    private val rawCredentials = AndroidCredentialsStore(context,
        context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0)
    private val boot = Settings.Global.getInt(context.contentResolver, Settings.Global.BOOT_COUNT, -1)
    private var pairing = rawCredentials.load()?.pairingId
    private val restored = store.load(pairing, boot)
    private var home = restored.home
    private val sampling = Mutex()
    private var activeDelivery: JobRequest? = null
    private val updates = MutableStateFlow(view(restored.state))
    val view = updates.asStateFlow()
    private val coordinator = AutoArmCoordinator(restored.state, {
        store.save(it, pairing, boot)
        updates.value = view(it)
    }, SystemClock::elapsedRealtimeNanos)

    init {
        if (!restored.state.enabled) cancelJobs()
        try {
            if (restored.state.result == AutoResult.HOME_UNREADABLE) {
                store.saveHome(null, restored.state, pairing, boot)
            } else {
                store.save(restored.state, pairing, boot)
            }
        } catch (_: Exception) {
            coordinator.disable(::cancelJobs, AutoResult.STORAGE, commit = {})
            updates.value = view(coordinator.state)
        }
    }

    val credentials: CredentialsStore = object : CredentialsStore {
        override fun load() = rawCredentials.load()
        override fun save(connection: SavedConnection) = synchronized(coordinator) {
            activeDelivery?.stop()
            rawCredentials.save(connection)
            pairing = connection.pairingId
            coordinator.reset(enabled = false)
            cancelJobs()
        }
        override fun clear() = synchronized(coordinator) {
            activeDelivery?.stop()
            coordinator.reset(enabled = false)
            rawCredentials.clear()
            pairing = null
            store.save(coordinator.state, null, boot)
            cancelJobs()
        }
    }

    private fun grant(name: String) = context.checkSelfPermission(name) == PackageManager.PERMISSION_GRANTED

    private fun view(state: AutomationState): GeofenceView {
        val battery = context.getSystemService(PowerManager::class.java)
        return GeofenceView(state, home != null, grant(permission.ACCESS_FINE_LOCATION),
            Build.VERSION.SDK_INT < 29 || grant(permission.ACCESS_BACKGROUND_LOCATION),
            runCatching { location.enabled }.getOrDefault(false),
            battery.isDeviceIdleMode || !battery.isIgnoringBatteryOptimizations(context.packageName))
    }

    fun refresh() = synchronized(coordinator) {
        coordinator.expirePending()
        if (ready()) register() else cancelJobs()
        updates.value = view(coordinator.state)
    }

    fun restart(packageReplaced: Boolean) = synchronized(coordinator) {
        if (packageReplaced && coordinator.state.enabled) {
            activeDelivery?.stop()
            coordinator.reset()
        }
        refresh()
    }

    private fun ready(generation: Long = coordinator.state.generation): Boolean {
        val state = coordinator.state
        if (!state.enabled || generation != state.generation || state.result == AutoResult.REPAIR) return false
        val permissions = view(state)
        val result = when {
            pairing == null || rawCredentials.load()?.pairingId != pairing -> AutoResult.REPAIR
            !permissions.homeSet -> AutoResult.HOME_UNREADABLE
            !permissions.precise || !permissions.background -> AutoResult.NEEDS_PERMISSION
            !permissions.locationEnabled -> AutoResult.LOCATION_OFF
            else -> return true
        }
        coordinator.disable(::cancelJobs, result)
        updates.value = view(coordinator.state)
        return false
    }

    fun enable(enabled: Boolean) = synchronized(coordinator) {
        if (coordinator.state.enabled != enabled) {
            if (enabled) {
                try {
                    coordinator.reset(enabled = true, commit = { store.saveEnabled(it, pairing, boot) })
                } catch (_: Exception) {
                    coordinator.disable(::cancelJobs, AutoResult.STORAGE, commit = {})
                }
            } else {
                // Still try to save the off state if the independent marker could not be written.
                runCatching { store.recordDisable() }
                coordinator.disable(::cancelJobs)
            }
        }
        refresh()
    }

    fun setRadius(radius: Int) = synchronized(coordinator) {
        val bounded = radius.coerceIn(100, 1000)
        if (coordinator.state.radius != bounded) {
            activeDelivery?.stop()
            coordinator.reset(radius = bounded)
        }
        refresh()
    }

    fun clearHome() = synchronized(coordinator) { replaceHome(null) }

    suspend fun setHome() {
        val generation = synchronized(coordinator) { coordinator.state.generation }
        if (!grant(permission.ACCESS_FINE_LOCATION)) return
        val point = location.setHome()
        currentCoroutineContext().ensureActive()
        synchronized(coordinator) {
            if (coordinator.state.generation != generation || !grant(permission.ACCESS_FINE_LOCATION)) return
            if (point == null) {
                updates.value = view(coordinator.state.copy(result = AutoResult.NO_FIX))
            } else {
                replaceHome(point)
            }
        }
    }

    private fun replaceHome(point: HomePoint?) {
        activeDelivery?.stop()
        try {
            coordinator.reset(enabled = coordinator.state.enabled && point != null, commit = { next ->
                store.saveHome(point, next, pairing, boot)
                home = point
            })
            refresh()
        } catch (_: Exception) {
            coordinator.reset(enabled = false, result = AutoResult.HOME_UNREADABLE)
            cancelJobs()
        }
    }

    fun manualAccepted() = synchronized(coordinator) {
        coordinator.manualAccepted()
        activeDelivery?.stop()
        scheduler.cancel(DELIVERY)
    }

    fun manual(expectedPair: String, write: () -> Status) = coordinator.manual {
        if (rawCredentials.load()?.pairingId != expectedPair) throw IOException("Connection changed")
        write()
    }

    private fun extras(generation: Long) = PersistableBundle().apply { putLong(GENERATION, generation) }

    @SuppressLint("MissingPermission")
    private fun register() {
        val state = coordinator.state
        val point = home ?: return
        if (scheduler.getPendingJob(PERIODIC)?.extras?.getLong(GENERATION) != state.generation) {
            scheduler.cancel(ACCELERATOR)
            scheduler.cancel(DELIVERY)
            val periodic = job(PERIODIC, GeofenceJobService::class.java, state.generation)
                .setPeriodic(15 * 60_000L).setPersisted(true).build()
            if (scheduler.schedule(periodic) != JobScheduler.RESULT_SUCCESS) {
                coordinator.problem(state.generation, AutoResult.SCHEDULING)
            }
        }
        if (state.intent != null && scheduler.getPendingJob(DELIVERY) == null) scheduleDelivery(state.generation)
        val old = registration.getInt("identity", 0)
        if (registration.getLong(GENERATION, -1) == state.generation &&
            proximity(old, state.generation, PendingIntent.FLAG_NO_CREATE) != null) return
        removeProximity(old)
        val identity = old + 1
        if (!registration.edit().putInt("identity", identity).putLong(GENERATION, state.generation).commit()) return
        val intent = proximity(identity, state.generation, PendingIntent.FLAG_UPDATE_CURRENT) ?: return
        // The periodic job remains the location source if the platform rejects proximity alerts.
        try {
            locations.addProximityAlert(point.latitude, point.longitude, state.radius.toFloat(), -1, intent)
        } catch (_: RuntimeException) {
            intent.cancel()
        }
    }

    private fun proximity(identity: Int, generation: Long, flag: Int): PendingIntent? =
        PendingIntent.getBroadcast(context, identity, Intent(context, GeofenceReceiver::class.java)
            .putExtra(GENERATION, generation).putExtra("registration", identity),
            flag or PendingIntent.FLAG_MUTABLE)

    private fun removeProximity(identity: Int) {
        proximity(identity, -1, PendingIntent.FLAG_NO_CREATE)?.let {
            runCatching { locations.removeProximityAlert(it) }
            it.cancel()
        }
    }

    private fun cancelJobs() {
        activeDelivery?.stop()
        scheduler.cancel(PERIODIC)
        scheduler.cancel(ACCELERATOR)
        scheduler.cancel(DELIVERY)
        removeProximity(registration.getInt("identity", 0))
    }

    fun trigger(generation: Long, identity: Int) = synchronized(coordinator) {
        if (generation != coordinator.state.generation ||
            identity != registration.getInt("identity", 0) || !coordinator.state.enabled) return
        if (scheduler.getPendingJob(ACCELERATOR) == null) {
            scheduler.schedule(job(ACCELERATOR, GeofenceJobService::class.java, generation)
                .setMinimumLatency(0).build())
        }
    }

    private fun job(id: Int, service: Class<*>, generation: Long) =
        JobInfo.Builder(id, ComponentName(context, service)).setExtras(extras(generation))

    private fun scheduleDelivery(generation: Long) {
        val delivery = job(DELIVERY, DeliveryJobService::class.java, generation)
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
            .setBackoffCriteria(10_000, JobInfo.BACKOFF_POLICY_LINEAR)
            .build()
        if (scheduler.schedule(delivery) != JobScheduler.RESULT_SUCCESS) {
            coordinator.problem(generation, AutoResult.SCHEDULING)
        }
    }

    suspend fun sample(generation: Long, request: JobRequest) = sampling.withLock {
        val setup = synchronized(coordinator) {
            if (!request.active || !ready(generation)) return
            val point = home ?: return
            val api = api(request, generation) ?: return
            point to api
        }
        val (point, api) = setup
        val baseline = try {
            api.status()
        } catch (error: Exception) {
            val code = (error as? ApiException)?.statusCode
            if (code == 401 || code == 404) {
                synchronized(coordinator) {
                    if (request.active && coordinator.state.generation == generation) {
                        coordinator.problem(generation, if (code == 401) AutoResult.REPAIR else AutoResult.UPDATE_SERVER)
                        if (code == 401) cancelJobs()
                    }
                }
                return
            }
            null
        }
        var lastReading = coordinator.state.decision.lastFixNs.coerceAtLeast(0)
        repeat(3) {
            currentCoroutineContext().ensureActive()
            if (!request.active || !synchronized(coordinator) { ready(generation) }) return
            val reading = location.fresh(lastReading).map { fix ->
                fix?.let {
                    lastReading = it.elapsedRealtimeNanos
                    val distance = if (it.hasValidPoint()) {
                        val result = FloatArray(1)
                        Location.distanceBetween(point.latitude, point.longitude, it.latitude, it.longitude, result)
                        result[0].toDouble()
                    } else Double.NaN
                    it.fix(distance)
                }
            }
            currentCoroutineContext().ensureActive()
            synchronized(coordinator) {
                if (!request.active || !ready(generation)) return
                val confirmed = coordinator.sampleReading(generation, reading, baseline) {
                    activeDelivery?.stop()
                    scheduler.cancel(DELIVERY)
                }
                if (reading.isFailure) {
                    updates.value = view(coordinator.state)
                    return
                }
                if (confirmed) {
                    activeDelivery?.stop()
                    if (coordinator.state.intent != null) scheduleDelivery(generation)
                    else scheduler.cancel(DELIVERY)
                    return
                }
            }
        }
        if (request.active) coordinator.problem(generation, AutoResult.NO_FIX)
    }

    fun deliver(generation: Long, request: JobRequest): Boolean {
        val api = synchronized(coordinator) {
            if (!request.active || !ready(generation)) return false
            val client = api(request, generation) ?: return false
            activeDelivery?.stop()
            activeDelivery = request
            client
        }
        return try {
            coordinator.deliver(generation, api) { request.active && ready(generation) }
        } finally {
            synchronized(coordinator) {
                if (activeDelivery === request) activeDelivery = null
                if (coordinator.state.result == AutoResult.REPAIR) cancelJobs()
            }
        }
    }

    private fun api(request: JobRequest, generation: Long): AutomationApi? {
        val connection = rawCredentials.load()?.takeIf { it.pairingId == pairing } ?: return null
        var sending: ArmIntent? = null
        val client = ApiClient(connection.serverUrl, { connection.token }, onArmCall = { call ->
            synchronized(coordinator) {
                val intent = sending
                if (call.request().method == "POST" &&
                    (intent == null || !coordinator.valid(generation, intent) { request.active && ready(generation) })
                ) throw IOException("Automatic request expired")
                request.track(call)
            }
        })
        return object : AutomationApi {
            override fun status() = client.status()
            override fun apply(intent: ArmIntent): Lease? {
                sending = intent
                return when (intent.action) {
                    AutoAction.ARM -> {
                        val status = client.autoArm(intent.baseline)
                        if (!status.armed || status.baseline != intent.baseline.copy(rev = intent.baseline.rev + 1)) {
                            throw IOException("Unexpected arm acknowledgement")
                        }
                        null
                    }
                    AutoAction.LEASE, AutoAction.RENEW -> client.lease(
                        intent.baseline, intent.leaseId, intent.operationId, intent.expectedOperationId)
                }
            }
        }
    }

    companion object {
        const val GENERATION = "generation"
        private const val PERIODIC = 110
        private const val ACCELERATOR = 111
        private const val DELIVERY = 112
        @SuppressLint("StaticFieldLeak") // The singleton receives only applicationContext.
        @Volatile private var instance: GeofenceManager? = null

        fun get(context: Context): GeofenceManager = instance ?: synchronized(this) {
            instance ?: GeofenceManager(context.applicationContext).also { instance = it }
        }
    }
}

internal class JobRequest {
    @Volatile var active = true
        private set
    private var call: Call? = null

    @Synchronized fun track(next: Call) {
        if (!active) throw IOException("Job stopped")
        call = next
    }

    @Synchronized fun stop() {
        active = false
        call?.cancel()
    }
}
