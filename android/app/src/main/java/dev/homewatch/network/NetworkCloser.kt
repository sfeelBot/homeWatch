package dev.homewatch.network

import java.util.concurrent.Executors

internal object NetworkCloser {
    private val executor = Executors.newCachedThreadPool { command ->
        Thread(command, "homewatch-network-close").apply {
            isDaemon = true
        }
    }

    fun execute(close: () -> Unit) {
        executor.execute {
            try {
                close()
            } catch (_: Exception) {
                // Cleanup runs on a background thread and is best effort.
            }
        }
    }
}
