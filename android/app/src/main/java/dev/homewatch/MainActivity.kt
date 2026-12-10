package dev.homewatch

import android.Manifest
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import dev.homewatch.alerts.AlertService
import dev.homewatch.network.ApiClient
import dev.homewatch.network.Event
import dev.homewatch.network.EventKind
import dev.homewatch.network.EventSource
import dev.homewatch.security.AndroidCredentialsStore
import dev.homewatch.ui.ApiHomeWatchApi
import dev.homewatch.ui.HomeWatchApp
import dev.homewatch.ui.HomeWatchController
import java.time.Instant
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class MainActivity : ComponentActivity() {
    private lateinit var controller: HomeWatchController
    private lateinit var worker: ExecutorService
    private lateinit var liveWorker: ExecutorService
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
        controller = HomeWatchController(
            credentialsStore = AndroidCredentialsStore(this, allowEmulator),
            apiFactory = { serverUrl, token -> ApiHomeWatchApi(ApiClient(serverUrl, token)) },
            worker = worker,
            liveWorker = liveWorker,
            ui = { command -> runOnUiThread(command) },
            allowEmulator = allowEmulator,
            onCredentialsReplaced = ::stopAlertService,
        )
        setContent {
            HomeWatchApp(
                controller = controller,
                alertsEnabled = AlertService.isRunning,
                notificationPermissionMissing = notificationPermissionMissing,
                onAlertsEnabledChange = ::updateAlertsEnabled,
            )
        }
        openEvent(intent)
    }

    override fun onStart() {
        super.onStart()
        notificationPermissionMissing = !hasNotificationPermission()
        controller.onStart()
    }

    override fun onStop() {
        controller.onStop()
        super.onStop()
    }

    override fun onDestroy() {
        controller.close()
        worker.shutdownNow()
        liveWorker.shutdownNow()
        super.onDestroy()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        openEvent(intent)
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
