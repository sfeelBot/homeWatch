package dev.homewatch

import android.content.pm.ApplicationInfo
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import dev.homewatch.network.ApiClient
import dev.homewatch.security.AndroidCredentialsStore
import dev.homewatch.ui.ApiHomeWatchApi
import dev.homewatch.ui.HomeWatchApp
import dev.homewatch.ui.HomeWatchController
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

class MainActivity : ComponentActivity() {
    private lateinit var controller: HomeWatchController
    private lateinit var worker: ExecutorService

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        val allowEmulator = applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0
        worker = Executors.newFixedThreadPool(3)
        controller = HomeWatchController(
            credentialsStore = AndroidCredentialsStore(this, allowEmulator),
            apiFactory = { serverUrl, token -> ApiHomeWatchApi(ApiClient(serverUrl, token)) },
            worker = worker,
            ui = { command -> runOnUiThread(command) },
            allowEmulator = allowEmulator,
        )
        setContent { HomeWatchApp(controller) }
    }

    override fun onStart() {
        super.onStart()
        controller.onStart()
    }

    override fun onStop() {
        controller.onStop()
        super.onStop()
    }

    override fun onDestroy() {
        controller.close()
        worker.shutdownNow()
        super.onDestroy()
    }
}
