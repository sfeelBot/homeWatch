package dev.homewatch.ui

import android.os.Build
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.List
import androidx.compose.material.icons.filled.Home
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.ListItem
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.dynamicDarkColorScheme
import androidx.compose.material3.dynamicLightColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import dev.homewatch.R
import dev.homewatch.network.ApiState
import dev.homewatch.network.CameraMode
import dev.homewatch.network.Event
import dev.homewatch.network.EventKind
import dev.homewatch.network.EventSource
import dev.homewatch.network.MicMode
import dev.homewatch.network.Status
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle
import java.util.Locale

private val LightColors = lightColorScheme(
    primary = Color(0xFF006B5B),
    onPrimary = Color.White,
    primaryContainer = Color(0xFF76F8DD),
    onPrimaryContainer = Color(0xFF00201A),
    secondary = Color(0xFF4B635C),
    error = Color(0xFFBA1A1A),
)

private val DarkColors = darkColorScheme(
    primary = Color(0xFF54DBC1),
    onPrimary = Color(0xFF00382E),
    primaryContainer = Color(0xFF005144),
    onPrimaryContainer = Color(0xFF76F8DD),
    secondary = Color(0xFFB2CCC3),
    error = Color(0xFFFFB4AB),
)

@Composable
fun HomeWatchApp(
    controller: HomeWatchController,
    alertsEnabled: Boolean,
    notificationPermissionMissing: Boolean,
    onAlertsEnabledChange: (Boolean) -> Unit,
    automation: @Composable () -> Unit,
) {
    val state = controller.state
    HomeWatchTheme {
        BackHandler(enabled = state.screen == AppScreen.EVENT_DETAIL) { controller.backFromDetail() }
        when (state.screen) {
            AppScreen.PAIRING -> PairingScreen(state.pairingBusy, state.message, controller::pair)
            AppScreen.HOME -> HomeScreen(
                state,
                alertsEnabled,
                notificationPermissionMissing,
                controller::setArmed,
                onAlertsEnabledChange,
                controller::refreshStatus,
                controller::retryLive,
                controller::selectCamera,
                controller::showHome,
                controller::showEvents,
                automation,
            )
            AppScreen.EVENTS -> EventListScreen(
                state,
                controller::showEvent,
                controller::refreshEvents,
                controller::loadMoreEvents,
                controller::showHome,
                controller::showEvents,
            )
            AppScreen.EVENT_DETAIL -> EventDetailScreen(state, controller::backFromDetail)
        }
    }
}

@Composable
private fun HomeWatchTheme(content: @Composable () -> Unit) {
    val dark = isSystemInDarkTheme()
    val context = LocalContext.current
    val colors = when {
        Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && dark -> dynamicDarkColorScheme(context)
        Build.VERSION.SDK_INT >= Build.VERSION_CODES.S -> dynamicLightColorScheme(context)
        dark -> DarkColors
        else -> LightColors
    }
    MaterialTheme(colorScheme = colors, content = content)
}

@Composable
private fun PairingScreen(
    busy: Boolean,
    message: UiMessage?,
    onPair: (String, String) -> Unit,
) {
    var url by rememberSaveable { mutableStateOf("") }
    var token by remember { mutableStateOf("") }
    Surface(modifier = Modifier.fillMaxSize()) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .imePadding()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 24.dp, vertical = 48.dp),
            verticalArrangement = Arrangement.Center,
        ) {
            Text(stringResource(R.string.pairing_title), style = MaterialTheme.typography.headlineMedium)
            Text(
                stringResource(R.string.pairing_explanation),
                modifier = Modifier.padding(top = 8.dp, bottom = 32.dp),
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                style = MaterialTheme.typography.bodyLarge,
            )
            OutlinedTextField(
                value = url,
                onValueChange = { url = it },
                modifier = Modifier.fillMaxWidth(),
                enabled = !busy,
                label = { Text(stringResource(R.string.server_url)) },
                placeholder = { Text(stringResource(R.string.server_url_example)) },
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
                singleLine = true,
            )
            OutlinedTextField(
                value = token,
                onValueChange = { token = it },
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(top = 16.dp),
                enabled = !busy,
                label = { Text(stringResource(R.string.access_token)) },
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
                visualTransformation = PasswordVisualTransformation(),
                singleLine = true,
            )
            message?.let { ErrorMessage(it, Modifier.padding(top = 16.dp)) }
            Button(
                onClick = { onPair(url, token) },
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(top = 24.dp)
                    .height(48.dp),
                enabled = !busy,
            ) {
                if (busy) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(22.dp),
                        color = MaterialTheme.colorScheme.onPrimary,
                        strokeWidth = 2.dp,
                    )
                    Spacer(Modifier.width(12.dp))
                }
                Text(stringResource(if (busy) R.string.connecting else R.string.connect))
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun HomeScreen(
    state: HomeWatchState,
    alertsEnabled: Boolean,
    notificationPermissionMissing: Boolean,
    onArmedChange: (Boolean) -> Unit,
    onAlertsEnabledChange: (Boolean) -> Unit,
    onRefresh: () -> Unit,
    onRetryLive: () -> Unit,
    onCameraChoice: (String) -> Unit,
    onHome: () -> Unit,
    onEvents: () -> Unit,
    automation: @Composable () -> Unit,
) {
    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(stringResource(R.string.app_name)) },
                actions = {
                    IconButton(onClick = onRefresh) {
                        Icon(Icons.Default.Refresh, contentDescription = stringResource(R.string.refresh_status))
                    }
                },
            )
        },
        bottomBar = { AppNavigation(AppScreen.HOME, onHome, onEvents) },
    ) { padding ->
        LazyColumn(modifier = Modifier.fillMaxSize(), contentPadding = padding) {
            if (state.statusLoading) item { LinearProgressIndicator(Modifier.fillMaxWidth()) }
            item {
                StatusSection(
                    state.status,
                    state.cameraKind,
                    state.armBusy,
                    alertsEnabled,
                    notificationPermissionMissing,
                    onArmedChange,
                    onAlertsEnabledChange,
                )
            }
            item {
                Text(
                    stringResource(R.string.live_view),
                    modifier = Modifier.padding(start = 24.dp, top = 28.dp, end = 24.dp, bottom = 12.dp),
                    style = MaterialTheme.typography.titleLarge,
                )
            }
            item { LiveView(state, onRetryLive) }
            if (state.camera.info != null) {
                item { CameraCard(state.camera, onCameraChoice) }
            }
            item { automation() }
            state.message?.takeUnless { it == UiMessage.TOO_MANY_STREAMS }?.let { message ->
                item { ErrorMessage(message, Modifier.padding(24.dp)) }
            }
            item { Spacer(Modifier.height(24.dp)) }
        }
    }
}

@Composable
private fun StatusSection(
    status: Status?,
    cameraKind: CameraMode?,
    armBusy: Boolean,
    alertsEnabled: Boolean,
    notificationPermissionMissing: Boolean,
    onArmedChange: (Boolean) -> Unit,
    onAlertsEnabledChange: (Boolean) -> Unit,
) {
    Text(
        stringResource(R.string.system_status),
        modifier = Modifier.padding(start = 24.dp, top = 24.dp, end = 24.dp, bottom = 8.dp),
        style = MaterialTheme.typography.titleLarge,
    )
    ListItem(
        headlineContent = { Text(stringResource(R.string.monitoring)) },
        supportingContent = {
            Text(stringResource(if (status?.armed == true) R.string.armed_description else R.string.disarmed_description))
        },
        trailingContent = {
            Switch(
                checked = status?.armed == true,
                onCheckedChange = onArmedChange,
                enabled = status != null && !armBusy,
            )
        },
    )
    HorizontalDivider()
    ListItem(
        headlineContent = { Text(stringResource(R.string.realtime_alerts)) },
        supportingContent = {
            Text(
                stringResource(
                    if (notificationPermissionMissing) R.string.notification_permission_required
                    else if (alertsEnabled) R.string.realtime_alerts_on
                    else R.string.realtime_alerts_off,
                ),
            )
        },
        trailingContent = {
            Switch(
                checked = alertsEnabled,
                onCheckedChange = onAlertsEnabledChange,
            )
        },
    )
    HorizontalDivider()
    ListItem(
        headlineContent = { Text(stringResource(R.string.connection)) },
        supportingContent = {
            Text(stringResource(if (status?.api == ApiState.UP) R.string.connected else R.string.checking_connection))
        },
    )
    ListItem(
        headlineContent = { Text(stringResource(R.string.camera)) },
        supportingContent = { Text(cameraText(cameraKind)) },
    )
    ListItem(
        headlineContent = { Text(stringResource(R.string.microphone)) },
        supportingContent = { Text(micText(status?.mic)) },
        trailingContent = {
            status?.let {
                Text(
                    stringResource(R.string.fps_value, it.fps),
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    style = MaterialTheme.typography.labelLarge,
                )
            }
        },
    )
}

@Composable
private fun LiveView(state: HomeWatchState, onRetry: () -> Unit) {
    Column(modifier = Modifier.padding(horizontal = 24.dp)) {
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .aspectRatio(4f / 3f)
                .background(MaterialTheme.colorScheme.surfaceVariant, RoundedCornerShape(20.dp)),
            contentAlignment = Alignment.Center,
        ) {
            val frame = state.liveFrame
            if (frame != null) {
                Image(
                    bitmap = frame.asImageBitmap(),
                    contentDescription = stringResource(R.string.live_view_description),
                    modifier = Modifier.fillMaxSize(),
                    contentScale = ContentScale.Fit,
                )
            } else {
                Text(
                    stringResource(if (state.liveLoading) R.string.opening_live_view else R.string.live_view_unavailable),
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
        }
        if (state.message == UiMessage.TOO_MANY_STREAMS) {
            ErrorMessage(state.message, Modifier.padding(top = 12.dp))
        }
        if (state.liveFrame == null && !state.liveLoading) {
            OutlinedButton(
                onClick = onRetry,
                modifier = Modifier
                    .padding(top = 8.dp)
                    .height(48.dp),
            ) { Text(stringResource(R.string.retry)) }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun EventListScreen(
    state: HomeWatchState,
    onEvent: (Event) -> Unit,
    onRefresh: () -> Unit,
    onLoadMore: () -> Unit,
    onHome: () -> Unit,
    onEvents: () -> Unit,
) {
    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(stringResource(R.string.events)) },
                actions = {
                    IconButton(onClick = onRefresh) {
                        Icon(Icons.Default.Refresh, contentDescription = stringResource(R.string.refresh_events))
                    }
                },
            )
        },
        bottomBar = { AppNavigation(AppScreen.EVENTS, onHome, onEvents) },
    ) { padding ->
        LazyColumn(modifier = Modifier.fillMaxSize(), contentPadding = padding) {
            if (state.eventsLoading) item { LinearProgressIndicator(Modifier.fillMaxWidth()) }
            state.message?.let { item { ErrorMessage(it, Modifier.padding(24.dp)) } }
            if (state.events.isEmpty() && !state.eventsLoading) {
                item {
                    Column(Modifier.padding(24.dp)) {
                        Text(stringResource(R.string.no_events), style = MaterialTheme.typography.titleMedium)
                        Text(
                            stringResource(R.string.no_events_description),
                            modifier = Modifier.padding(top = 8.dp),
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                }
            }
            items(state.events, key = Event::id) { event ->
                EventRow(event = event, onClick = { onEvent(event) })
                HorizontalDivider()
            }
            if (state.canLoadMoreEvents && state.events.isNotEmpty()) {
                item {
                    OutlinedButton(
                        onClick = onLoadMore,
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(24.dp)
                            .height(48.dp),
                        enabled = !state.eventsLoading,
                    ) { Text(stringResource(R.string.load_older_events)) }
                }
            }
            item { Spacer(Modifier.height(16.dp)) }
        }
    }
}

@Composable
private fun EventRow(event: Event, onClick: () -> Unit) {
    ListItem(
        headlineContent = { Text(eventKindText(event.kind)) },
        supportingContent = { Text(eventTime(event)) },
        overlineContent = { Text(eventSourceText(event.source)) },
        trailingContent = {
            Text(
                stringResource(if (event.hasSnapshot) R.string.snapshot_available else R.string.no_snapshot),
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                style = MaterialTheme.typography.labelMedium,
            )
        },
        modifier = Modifier.clickable(onClick = onClick),
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun EventDetailScreen(state: HomeWatchState, onBack: () -> Unit) {
    val event = state.selectedEvent ?: return
    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(stringResource(R.string.event_detail)) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = stringResource(R.string.go_back))
                    }
                },
            )
        },
    ) { padding ->
        LazyColumn(modifier = Modifier.fillMaxSize(), contentPadding = padding) {
            item {
                Text(
                    eventKindText(event.kind),
                    modifier = Modifier.padding(start = 24.dp, top = 24.dp, end = 24.dp),
                    style = MaterialTheme.typography.headlineMedium,
                )
                Text(
                    eventTime(event),
                    modifier = Modifier.padding(horizontal = 24.dp, vertical = 8.dp),
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    style = MaterialTheme.typography.bodyLarge,
                )
            }
            item {
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 24.dp, vertical = 16.dp)
                        .aspectRatio(4f / 3f)
                        .background(MaterialTheme.colorScheme.surfaceVariant, RoundedCornerShape(20.dp)),
                    contentAlignment = Alignment.Center,
                ) {
                    when {
                        state.snapshot != null -> Image(
                            bitmap = state.snapshot.asImageBitmap(),
                            contentDescription = stringResource(R.string.event_snapshot_description),
                            modifier = Modifier.fillMaxSize(),
                            contentScale = ContentScale.Fit,
                        )
                        state.snapshotLoading -> CircularProgressIndicator()
                        else -> Text(stringResource(R.string.no_snapshot))
                    }
                }
            }
            state.message?.let { item { ErrorMessage(it, Modifier.padding(horizontal = 24.dp)) } }
            item {
                ListItem(
                    headlineContent = { Text(stringResource(R.string.event_source)) },
                    supportingContent = { Text(eventSourceText(event.source)) },
                )
            }
            if (event.detail.isNotEmpty()) {
                item {
                    ListItem(
                        headlineContent = { Text(stringResource(R.string.event_information)) },
                        supportingContent = { Text(event.detail.entries.joinToString("\n") { "${it.key}: ${it.value}" }) },
                    )
                }
            }
        }
    }
}

@Composable
private fun AppNavigation(selected: AppScreen, onHome: () -> Unit, onEvents: () -> Unit) {
    NavigationBar {
        NavigationBarItem(
            selected = selected == AppScreen.HOME,
            onClick = onHome,
            icon = { Icon(Icons.Default.Home, contentDescription = null) },
            label = { Text(stringResource(R.string.home)) },
        )
        NavigationBarItem(
            selected = selected == AppScreen.EVENTS,
            onClick = onEvents,
            icon = { Icon(Icons.AutoMirrored.Filled.List, contentDescription = null) },
            label = { Text(stringResource(R.string.events)) },
        )
    }
}

@Composable
private fun ErrorMessage(message: UiMessage, modifier: Modifier = Modifier) {
    Text(
        text = uiMessageText(message),
        modifier = modifier.semantics { liveRegion = LiveRegionMode.Polite },
        color = MaterialTheme.colorScheme.error,
        style = MaterialTheme.typography.bodyMedium,
    )
}

@Composable
private fun uiMessageText(message: UiMessage): String = stringResource(
    when (message) {
        UiMessage.INVALID_URL -> R.string.error_invalid_url
        UiMessage.TOKEN_REQUIRED -> R.string.error_token_required
        UiMessage.BAD_TOKEN -> R.string.error_bad_token
        UiMessage.PC_UNREACHABLE -> R.string.error_pc_unreachable
        UiMessage.TOO_MANY_STREAMS -> R.string.error_too_many_streams
        UiMessage.INVALID_RESPONSE -> R.string.error_invalid_response
        UiMessage.REQUEST_FAILED -> R.string.error_request_failed
    },
)

@Composable
private fun cameraText(camera: CameraMode?): String = stringResource(
    when (camera) {
        CameraMode.STARTING -> R.string.camera_starting
        CameraMode.DEPTH -> R.string.camera_depth
        CameraMode.RGB -> R.string.camera_rgb
        null -> R.string.device_off
    },
)

@Composable
private fun micText(mic: MicMode?): String =
    stringResource(if (mic == MicMode.ON) R.string.device_on else R.string.device_off)

@Composable
private fun eventKindText(kind: EventKind): String =
    stringResource(if (kind == EventKind.PERSON) R.string.person_detected else R.string.voice_detected)

@Composable
private fun eventSourceText(source: EventSource): String = stringResource(
    when (source) {
        EventSource.DEPTH -> R.string.source_depth
        EventSource.RGB -> R.string.source_rgb
        EventSource.AUDIO -> R.string.source_audio
    },
)

@Composable
private fun eventTime(event: Event): String {
    val formatter = remember {
        DateTimeFormatter.ofLocalizedDateTime(FormatStyle.MEDIUM, FormatStyle.SHORT)
            .withLocale(Locale.KOREAN)
            .withZone(ZoneId.systemDefault())
    }
    return formatter.format(event.timestamp)
}
