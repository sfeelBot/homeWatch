package dev.homewatch.geofence

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

class GeofenceReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        GeofenceManager.get(context).trigger(
            intent.getLongExtra(GeofenceManager.GENERATION, -1),
            intent.getIntExtra("registration", -1),
        )
    }
}
