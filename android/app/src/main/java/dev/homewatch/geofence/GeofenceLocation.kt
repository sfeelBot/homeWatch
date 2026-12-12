package dev.homewatch.geofence

import android.annotation.SuppressLint
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Bundle
import android.os.CancellationSignal
import android.os.Looper
import android.os.SystemClock
import java.util.concurrent.Executor
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull

internal suspend fun <T> readLocation(read: suspend () -> T?): Result<T?> = try {
    Result.success(read())
} catch (error: RuntimeException) {
    if (error is CancellationException) throw error
    Result.failure(IllegalStateException("Location provider failed"))
}

internal class GeofenceLocation(
    private val manager: LocationManager,
    private val mainExecutor: Executor,
) {
    val enabled: Boolean get() = if (Build.VERSION.SDK_INT >= 28) manager.isLocationEnabled
        else manager.isProviderEnabled(LocationManager.GPS_PROVIDER) ||
            manager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)

    suspend fun fresh(previousNs: Long = 0): Result<Location?> {
        delay(nextFixDelayMillis(previousNs, SystemClock.elapsedRealtimeNanos(), Build.VERSION.SDK_INT >= 30))
        return readLocation { current() }
    }

    private suspend fun current(): Location? = withTimeoutOrNull(30_000) {
        withTimeoutOrNull(20_000) { from(LocationManager.GPS_PROVIDER) }
            ?: from(LocationManager.NETWORK_PROVIDER)
    }

    @SuppressLint("MissingPermission") // Permission is checked by the caller and again at delivery.
    @Suppress("DEPRECATION")
    private suspend fun from(provider: String): Location? = suspendCancellableCoroutine { continuation ->
        fun found(location: Location?) {
            if (continuation.isActive) continuation.resume(location)
        }
        try {
            if (!manager.isProviderEnabled(provider)) {
                found(null)
            } else if (Build.VERSION.SDK_INT >= 30) {
                val signal = CancellationSignal()
                manager.getCurrentLocation(provider, signal, mainExecutor, ::found)
                continuation.invokeOnCancellation { runCatching { signal.cancel() } }
            } else {
                // These callbacks were abstract on API 26-29.
                val listener = object : LocationListener {
                    override fun onLocationChanged(location: Location) = found(location)
                    override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) = Unit
                    override fun onProviderEnabled(provider: String) = Unit
                    override fun onProviderDisabled(provider: String) {
                        runCatching { manager.removeUpdates(this) }
                        found(null)
                    }
                }
                manager.requestSingleUpdate(provider, listener, Looper.getMainLooper())
                continuation.invokeOnCancellation { runCatching { manager.removeUpdates(listener) } }
            }
        } catch (error: RuntimeException) {
            if (continuation.isActive) continuation.resumeWithException(error)
        }
    }

    suspend fun setHome(): HomePoint? {
        var previous = -1L
        var lastReading = 0L
        repeat(3) {
            val reading = fresh(lastReading)
            if (reading.isFailure) previous = -1
            val location = reading.getOrNull() ?: return@repeat
            lastReading = location.elapsedRealtimeNanos
            val point = location.fix(if (location.hasValidPoint()) 0.0 else Double.NaN)
            if (!point.qualifies(SystemClock.elapsedRealtimeNanos(), 50f, previous)) {
                previous = -1
                return@repeat
            }
            if (previous >= 0 && point.timeNs - previous >= 10 * SECOND_NS) {
                return HomePoint(location.latitude, location.longitude)
            }
            if (previous < 0) previous = point.timeNs
        }
        return null
    }
}

@Suppress("DEPRECATION")
internal fun Location.fix(distance: Double) = Fix(elapsedRealtimeNanos, distance,
    if (hasAccuracy()) accuracy else Float.NaN,
    if (Build.VERSION.SDK_INT >= 31) isMock else isFromMockProvider)


internal fun Location.hasValidPoint() = latitude in -90.0..90.0 && longitude in -180.0..180.0

internal fun nextFixDelayMillis(previousNs: Long, now: Long, modern: Boolean): Long {
    if (previousNs <= 0 || previousNs > now) return 0
    // getCurrentLocation can return the same cached fix for up to 30 seconds.
    val spacingMs = if (modern) 31_000L else 10_000L
    return (spacingMs - (now - previousNs) / 1_000_000L).coerceAtLeast(0)
}
