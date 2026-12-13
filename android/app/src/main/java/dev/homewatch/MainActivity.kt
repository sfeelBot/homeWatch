package dev.homewatch

import android.Manifest
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.Settings
import android.os.Build
import android.os.Bundle
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import dev.homewatch.alerts.AlertService
import dev.homewatch.network.ApiClient
import dev.homewatch.network.Event
import dev.homewatch.network.EventKind
import dev.homewatch.network.EventSource
import dev.homewatch.geofence.AutoResult
import dev.homewatch.geofence.GeofenceManager
import dev.homewatch.ui.AutoArmCard
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import dev.homewatch.ui.ApiHomeWatchApi
import dev.homewatch.ui.HomeWatchApp
import dev.homewatch.ui.HomeWatchController
import java.time.Instant
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class MainActivity : ComponentActivity() {
    private lateinit var geofence: GeofenceManager
    private val geofenceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private var homeJob: Job? = null
    private var homeSetupBusy by mutableStateOf(false)
    private var setHomeAfterGrant = false
    private var requestedPrecise = false
    private val locationPermission = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) {
        geofence.refresh()
        if (setHomeAfterGrant && geofence.view.value.precise) setHome()
        setHomeAfterGrant = false
    }

    private lateinit var controller: HomeWatchController
    private lateinit var worker: ExecutorService
    private lateinit var liveWorker: ExecutorService
    private lateinit var cameraWorker: ExecutorService
    private var notificationPermissionMissing by mutableStateOf(false)
    private var startAlertsAfterPermission = false
    private val notificationPermission = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        notificationPermissionMissing = !granted
        if (granted && startAlertsAfterPermission) startAlertService()
        startAlertsAfterPermission = false
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        val allowEmulator = applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0
        worker = Executors.newFixedThreadPool(2)
        liveWorker = Executors.newSingleThreadExecutor()
        cameraWorker = Executors.newSingleThreadExecutor()
        geofence = GeofenceManager.get(this)
        controller = HomeWatchController(
            credentialsStore = geofence.credentials,
            apiFactory = { serverUrl, token -> ApiHomeWatchApi(ApiClient(serverUrl, token)) },
            worker = worker,
            liveWorker = liveWorker,
            cameraWorker = cameraWorker,
            ui = { command -> runOnUiThread(command) },
            allowEmulator = allowEmulator,
            onCredentialsReplaced = ::stopAlertService,
            onManualAccepted = geofence::manualAccepted,
            manualWrite = geofence::manual,
        )
        setContent {
            val auto by geofence.view.collectAsState()
            LaunchedEffect(auto.state.resultTimeMs, auto.state.result) {
                if (auto.state.result in setOf(AutoResult.ARMED, AutoResult.DISARMED, AutoResult.RENEWED,
                        AutoResult.REPAIR, AutoResult.CONFLICT)) {
                    controller.onAutomationResult()
                }
            }
            HomeWatchApp(
                controller = controller,
                alertsEnabled = AlertService.isRunning,
                notificationPermissionMissing = notificationPermissionMissing,
                onAlertsEnabledChange = ::updateAlertsEnabled,
                automation = {
                    val currentStatus = controller.state.status
                    AutoArmCard(auto, currentStatus?.let { it.baseline != null }, homeSetupBusy, geofence::enable, geofence::setRadius,
                        ::setHome, geofence::clearHome, { requestPrecise() },
                        ::requestBackground, ::openLocationSettings)
                },
            )
        }
        openEvent(intent)
    }

    override fun onStart() {
        super.onStart()
        notificationPermissionMissing = !hasNotificationPermission()
        controller.onStart()
    }

    override fun onResume() {
        super.onResume()
        geofence.refresh()
    }

    override fun onStop() {
        homeJob?.cancel()
        controller.onStop()
        super.onStop()
    }

    override fun onDestroy() {
        geofenceScope.cancel()
        controller.close()
        worker.shutdownNow()
        liveWorker.shutdownNow()
        cameraWorker.shutdownNow()
        super.onDestroy()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        openEvent(intent)
    }

    private fun requestPrecise(setHome: Boolean = false) {
        if (requestedPrecise && !shouldShowRequestPermissionRationale(Manifest.permission.ACCESS_FINE_LOCATION)) {
            openPermissionSettings()
            return
        }
        requestedPrecise = true
        setHomeAfterGrant = setHome
        locationPermission.launch(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION,
            Manifest.permission.ACCESS_COARSE_LOCATION))
    }

    private fun requestBackground() {
        if (!geofence.view.value.precise) {
            requestPrecise()
        } else if (Build.VERSION.SDK_INT >= 30) {
            openPermissionSettings()
        } else if (Build.VERSION.SDK_INT == 29) {
            locationPermission.launch(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION,
                Manifest.permission.ACCESS_COARSE_LOCATION, Manifest.permission.ACCESS_BACKGROUND_LOCATION))
        }
    }

    private fun openPermissionSettings() {
        startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.fromParts("package", packageName, null)))
    }

    private fun openLocationSettings() {
        startActivity(Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS))
    }

    private fun setHome() {
        if (!geofence.view.value.precise) {
            requestPrecise(setHome = true)
            return
        }
        if (homeSetupBusy) return
        homeSetupBusy = true
        homeJob = geofenceScope.launch {
            try {
                withContext(Dispatchers.IO) { geofence.setHome() }
            } finally {
                homeSetupBusy = false
            }
        }
    }

    private fun updateAlertsEnabled(enabled: Boolean) {
        if (!enabled) {
            stopAlertService()
            return
        }
        if (!hasNotificationPermission()) {
            startAlertsAfterPermission = true
            notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
            return
        }
        startAlertService()
    }

    private fun startAlertService() {
        startForegroundService(Intent(this, AlertService::class.java))
        notificationPermissionMissing = false
    }

    private fun hasNotificationPermission(): Boolean =
        Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

    private fun stopAlertService() {
        stopService(Intent(this, AlertService::class.java))
    }

    private fun openEvent(intent: Intent?) {
        val id = intent?.getLongExtra(AlertService.EXTRA_EVENT_ID, 0) ?: return
        if (id <= 0) return
        val event = try {
            Event(
                id = id,
                timestamp = Instant.parse(intent.getStringExtra(AlertService.EXTRA_EVENT_TIMESTAMP)),
                kind = EventKind.valueOf(requireNotNull(intent.getStringExtra(AlertService.EXTRA_EVENT_KIND))),
                source = EventSource.valueOf(requireNotNull(intent.getStringExtra(AlertService.EXTRA_EVENT_SOURCE))),
                detail = emptyMap(),
                hasSnapshot = intent.getBooleanExtra(AlertService.EXTRA_EVENT_HAS_SNAPSHOT, false),
            )
        } catch (_: Exception) {
            return
        }
        controller.showEvent(event)
        intent.removeExtra(AlertService.EXTRA_EVENT_ID)
    }
}
