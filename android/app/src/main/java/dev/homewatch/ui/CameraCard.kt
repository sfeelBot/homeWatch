package dev.homewatch.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Card
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.pluralStringResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import dev.homewatch.R
import dev.homewatch.network.CameraMode

@Composable
internal fun CameraCard(panel: CameraPanel, select: (String) -> Unit) {
    val info = panel.info ?: return
    var expanded by remember(info.instanceId) { mutableStateOf(false) }
    val enabled = !panel.working && !panel.switching
    Card(Modifier.fillMaxWidth().padding(horizontal = 24.dp, vertical = 12.dp)) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(stringResource(R.string.camera_title), style = MaterialTheme.typography.titleMedium)
            Box {
                OutlinedButton(onClick = { expanded = true }, enabled = enabled) {
                    Text(cameraLabel(info.choice))
                }
                DropdownMenu(expanded = expanded && enabled, onDismissRequest = { expanded = false }) {
                    info.options.forEach { option ->
                        DropdownMenuItem(
                            text = {
                                val label = cameraLabel(option.choice)
                                Text(if (option.available == false) {
                                    stringResource(R.string.camera_unavailable, label)
                                } else label)
                            },
                            enabled = option.available != false,
                            onClick = {
                                expanded = false
                                select(option.choice)
                            },
                        )
                    }
                }
            }
            if (info.kind == CameraMode.RGB) {
                Text(stringResource(R.string.camera_rgb_note), style = MaterialTheme.typography.bodySmall)
            }
            val message = panel.message ?: if (panel.switching) CameraMessage.SWITCHING else null
            val feedback = when {
                message != null -> cameraMessage(message, panel.retryAfterS)
                panel.learning -> stringResource(R.string.camera_learning)
                info.kind == null -> stringResource(R.string.camera_no_video)
                else -> null
            }
            feedback?.let {
                Text(it, Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                    style = MaterialTheme.typography.bodySmall)
            }
        }
    }
}

@Composable
private fun cameraLabel(choice: String): String = when (choice) {
    "auto" -> stringResource(R.string.camera_auto)
    "realsense" -> stringResource(R.string.camera_realsense)
    else -> stringResource(R.string.camera_webcam, choice.substringAfter(':'))
}

@Composable
private fun cameraMessage(message: CameraMessage, retryAfterS: Int?): String {
    if (message == CameraMessage.COOLDOWN && retryAfterS != null) {
        return pluralStringResource(R.plurals.camera_cooldown_seconds, retryAfterS, retryAfterS)
    }
    return stringResource(when (message) {
        CameraMessage.SWITCHING -> R.string.camera_switching
        CameraMessage.STILL_SWITCHING -> R.string.camera_still_switching
        CameraMessage.UNCONFIRMED -> R.string.camera_unconfirmed
        CameraMessage.BUSY -> R.string.camera_busy
        CameraMessage.RESTARTED -> R.string.camera_restarted
        CameraMessage.OPEN_FAILED -> R.string.camera_open_failed
        CameraMessage.NO_FRAME -> R.string.camera_no_frame
        CameraMessage.SAVE_FAILED -> R.string.camera_save_failed
        CameraMessage.TIMEOUT -> R.string.camera_timeout
        CameraMessage.REQUEST_FAILED -> R.string.camera_request_failed
        CameraMessage.COOLDOWN -> R.string.camera_cooldown
    })
}
