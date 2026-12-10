package dev.homewatch.alerts

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import dev.homewatch.MainActivity
import dev.homewatch.R
import dev.homewatch.network.ApiClient
import dev.homewatch.network.ApiException
import dev.homewatch.network.Event
import dev.homewatch.network.EventKind
import dev.homewatch.security.AndroidCredentialsStore
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

class AlertService : Service() {
    private lateinit var worker: ScheduledExecutorService
    private var connection: AlertConnection? = null

    override fun onCreate() {
        super.onCreate()
        isRunning = true
        createChannels()
        startAsForeground(serviceNotification(getString(R.string.alert_service_connecting)))
        worker = Executors.newSingleThreadScheduledExecutor()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (connection != null) return START_STICKY
        val allowEmulator = applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0
        val saved = AndroidCredentialsStore(this, allowEmulator).load()
        if (saved == null) {
            stopSelf()
            return START_NOT_STICKY
        }
        val api = ApiClient(saved.serverUrl, token = { saved.token })
        connection = AlertConnection(
            openWebSocket = api::openWebSocket,
            confirmUnauthorized = {
                try {
                    api.status()
                    false
                } catch (error: ApiException) {
                    error.statusCode == 401
                } catch (_: Exception) {
                    false
                }
            },
            schedule = { delay, command -> worker.schedule(command, delay, TimeUnit.MILLISECONDS) },
            onEvent = ::showEventNotification,
            onUnauthorized = ::stopSelf,
        ).also(AlertConnection::start)
        return START_STICKY
    }

    override fun onDestroy() {
        connection?.stop()
        connection = null
        if (::worker.isInitialized) worker.shutdownNow()
        isRunning = false
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startAsForeground(notification: Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                SERVICE_NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE,
            )
        } else {
            startForeground(SERVICE_NOTIFICATION_ID, notification)
        }
    }

    private fun createChannels() {
        notificationManager.createNotificationChannels(
            listOf(
                NotificationChannel(
                    SERVICE_CHANNEL_ID,
                    getString(R.string.alert_service_channel),
                    NotificationManager.IMPORTANCE_LOW,
                ),
                NotificationChannel(
                    EVENT_CHANNEL_ID,
                    getString(R.string.event_alert_channel),
                    NotificationManager.IMPORTANCE_HIGH,
                ),
            ),
        )
    }

    private fun serviceNotification(text: String): Notification =
        NotificationCompat.Builder(this, SERVICE_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher)
            .setContentTitle(getString(R.string.alert_service_title))
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(openAppIntent())
            .build()

    private fun showEventNotification(event: Event) {
        val title = getString(
            if (event.kind == EventKind.PERSON) R.string.person_detected else R.string.voice_detected,
        )
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra(EXTRA_EVENT_ID, event.id)
            putExtra(EXTRA_EVENT_TIMESTAMP, event.timestamp.toString())
            putExtra(EXTRA_EVENT_KIND, event.kind.name)
            putExtra(EXTRA_EVENT_SOURCE, event.source.name)
            putExtra(EXTRA_EVENT_HAS_SNAPSHOT, event.hasSnapshot)
        }
        val pending = PendingIntent.getActivity(
            this,
            event.id.hashCode(),
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notification = NotificationCompat.Builder(this, EVENT_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher)
            .setContentTitle(title)
            .setContentText(getString(R.string.tap_to_view_event))
            .setContentIntent(pending)
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .build()
        notificationManager.notify(EVENT_NOTIFICATION_TAG, event.id.hashCode(), notification)
    }

    private fun openAppIntent(): PendingIntent = PendingIntent.getActivity(
        this,
        0,
        Intent(this, MainActivity::class.java),
        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
    )

    private val notificationManager: NotificationManager
        get() = getSystemService(NotificationManager::class.java)

    companion object {
        const val EXTRA_EVENT_ID = "dev.homewatch.event.ID"
        const val EXTRA_EVENT_TIMESTAMP = "dev.homewatch.event.TIMESTAMP"
        const val EXTRA_EVENT_KIND = "dev.homewatch.event.KIND"
        const val EXTRA_EVENT_SOURCE = "dev.homewatch.event.SOURCE"
        const val EXTRA_EVENT_HAS_SNAPSHOT = "dev.homewatch.event.HAS_SNAPSHOT"

        var isRunning by mutableStateOf(false)
            private set

        private const val SERVICE_CHANNEL_ID = "alert_service"
        private const val EVENT_CHANNEL_ID = "security_events"
        private const val EVENT_NOTIFICATION_TAG = "event"
        private const val SERVICE_NOTIFICATION_ID = 1
    }
}
