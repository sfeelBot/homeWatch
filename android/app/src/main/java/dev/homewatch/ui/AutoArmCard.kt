package dev.homewatch.ui

import android.os.SystemClock
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Slider
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import dev.homewatch.R
import dev.homewatch.geofence.AutoResult
import dev.homewatch.geofence.GeofenceView
import dev.homewatch.geofence.MAX_FIX_AGE_NS
import kotlinx.coroutines.delay
import java.text.DateFormat
import java.util.Date
import kotlin.math.roundToInt

@Composable
internal fun AutoArmCard(
    view: GeofenceView,
    serverSupported: Boolean?,
    settingHome: Boolean,
    onAuto: (Boolean) -> Unit,
    onRadius: (Int) -> Unit,
    onSetHome: () -> Unit,
    onClearHome: () -> Unit,
    onPrecise: () -> Unit,
    onBackground: () -> Unit,
    onLocation: () -> Unit,
) {
    val state = view.state
    val intent = state.intent
    var expired by remember(intent) { mutableStateOf(false) }
    LaunchedEffect(intent) {
        if (intent != null) {
            delay(((intent.confirmedNs + MAX_FIX_AGE_NS - SystemClock.elapsedRealtimeNanos()) /
                1_000_000L).coerceAtLeast(0))
            expired = true
        }
    }
    val result = when {
        state.result == AutoResult.STORAGE -> state.result
        serverSupported == false -> AutoResult.UPDATE_SERVER
        expired && state.result == AutoResult.PENDING -> AutoResult.EXPIRED
        else -> state.result
    }
    val title = stringResource(R.string.auto_title)
    var radius by remember(state.radius) { mutableFloatStateOf(state.radius.toFloat()) }
    Card(modifier = Modifier.fillMaxWidth().padding(horizontal = 24.dp, vertical = 16.dp)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically) {
                Text(title, Modifier.weight(1f), style = MaterialTheme.typography.titleMedium)
                Switch(
                    checked = state.enabled,
                    onCheckedChange = onAuto,
                    enabled = state.enabled || view.homeSet && view.precise && view.background &&
                        view.locationEnabled && result !in setOf(AutoResult.REPAIR, AutoResult.UPDATE_SERVER),
                    modifier = Modifier.semantics { contentDescription = title },
                )
            }
            Text(stringResource(if (view.homeSet) R.string.auto_home_set else R.string.auto_home_missing))
            TextButton(onClick = onSetHome, enabled = !settingHome && view.locationEnabled) {
                Text(stringResource(if (settingHome) R.string.auto_setting_home else R.string.auto_set_home))
            }
            if (view.homeSet) TextButton(onClick = onClearHome, enabled = !settingHome) {
                Text(stringResource(R.string.auto_clear_home))
            }
            val radiusLabel = stringResource(R.string.auto_radius, radius.roundToInt())
            Text(radiusLabel)
            Slider(value = radius, onValueChange = { radius = it },
                onValueChangeFinished = { onRadius(radius.roundToInt()) }, valueRange = 100f..1000f,
                modifier = Modifier.semantics { contentDescription = radiusLabel })
            Text(stringResource(if (view.precise) R.string.auto_precise_granted else R.string.auto_precise_needed))
            if (!view.precise) TextButton(onClick = onPrecise) { Text(stringResource(R.string.auto_grant_precise)) }
            Text(stringResource(if (view.background) R.string.auto_background_granted else R.string.auto_background_needed))
            if (view.precise && !view.background) TextButton(onClick = onBackground) {
                Text(stringResource(R.string.auto_grant_background))
            }
            if (!view.locationEnabled) TextButton(onClick = onLocation) {
                Text(stringResource(R.string.auto_location_off))
            }
            if (state.decision.paused) Text(stringResource(R.string.auto_paused))
            if (view.batteryRestricted && state.enabled) Text(stringResource(R.string.auto_battery))
            Text(stringResource(R.string.auto_best_effort), style = MaterialTheme.typography.bodySmall)
            val message = autoResultMessage(result)
            if (state.lastConfirmed != null && state.lastConfirmed != result) {
                val last = when (state.lastConfirmed) {
                    AutoResult.ARMED -> R.string.auto_armed
                    AutoResult.DISARMED -> R.string.auto_disarmed
                    else -> R.string.auto_renewed
                }
                Text(stringResource(R.string.auto_result_time, stringResource(last),
                    DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT)
                        .format(Date(state.lastConfirmedMs))))
            }
            if (message != null) {
                val text = stringResource(message)
                Text(if (state.resultTimeMs == 0L) text else stringResource(R.string.auto_result_time,
                    text, DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT)
                        .format(Date(state.resultTimeMs))))
            }
        }
    }
}

internal fun autoResultMessage(result: AutoResult): Int? = when (result) {
    AutoResult.NONE -> null
    AutoResult.PENDING -> R.string.auto_pending
    AutoResult.ARMED -> R.string.auto_armed
    AutoResult.DISARMED -> R.string.auto_disarmed
    AutoResult.RENEWED -> R.string.auto_renewed
    AutoResult.EXPIRED -> R.string.auto_expired
    AutoResult.CONFLICT -> R.string.auto_conflict
    AutoResult.UNREACHABLE -> R.string.auto_unreachable
    AutoResult.UPDATE_SERVER -> R.string.auto_update_server
    AutoResult.REPAIR -> R.string.auto_repair
    AutoResult.NEEDS_PERMISSION -> R.string.auto_permission_revoked
    AutoResult.LOCATION_OFF -> R.string.auto_location_off
    AutoResult.NO_FIX -> R.string.auto_no_fix
    AutoResult.HOME_UNREADABLE -> R.string.auto_home_unreadable
    AutoResult.SCHEDULING -> R.string.auto_scheduling
    AutoResult.STORAGE -> R.string.auto_storage
}
