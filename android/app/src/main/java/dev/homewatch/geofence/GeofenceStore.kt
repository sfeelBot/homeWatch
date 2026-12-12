package dev.homewatch.geofence

import android.content.Context
import dev.homewatch.network.ArmBaseline
import dev.homewatch.security.KeystoreCipher
import java.io.File
import org.json.JSONObject

internal class HomePoint(val latitude: Double, val longitude: Double)

internal class RestoredHome(val state: AutomationState, val home: HomePoint?)

internal fun restoreHome(state: AutomationState, decrypt: () -> HomePoint?): RestoredHome = try {
    RestoredHome(state, decrypt())
} catch (_: Exception) {
    RestoredHome(state.reset(enabled = false, result = AutoResult.HOME_UNREADABLE), null)
}

internal fun restoreState(
    json: JSONObject, pairing: String?, boot: Int, disableRequested: Boolean = false,
): AutomationState {
    val default = AutomationState(generation = json.optLong("generation"),
        enabled = json.optBoolean("enabled") && pairing != null,
        radius = json.optInt("radius", 150).coerceIn(100, 1000))
    if (disableRequested && default.enabled) {
        return default.reset(enabled = false, result = AutoResult.STORAGE)
    }
    val samePair = pairing != null && pairing == json.optString("pairing")
    val sameBoot = boot != -1 && boot == json.optInt("boot", -1)
    if (!samePair) return default.reset(enabled = false)
    val state = runCatching { decodeState(json, default) }.getOrElse { return default.reset(enabled = false) }
    if (!sameBoot) return state.copy(
        generation = state.generation + 1,
        decision = DecisionState(paused = state.decision.paused),
        outsideDelivered = false,
        outsideBaseline = null,
        intent = null,
        result = if (state.intent == null) state.result else AutoResult.EXPIRED,
    )
    // A previous process may have failed to persist invalidation. Require fresh fixes before disarming.
    val dropIntent = state.intent?.action in setOf(AutoAction.LEASE, AutoAction.RENEW)
    return state.copy(
        decision = if (state.decision.candidate?.side == Side.INSIDE)
            state.decision.copy(candidate = null) else state.decision,
        intent = if (dropIntent) null else state.intent,
        result = if (dropIntent) AutoResult.EXPIRED else state.result,
    )
}

internal class GeofenceStore(context: Context) {
    private val prefs = context.getSharedPreferences("geofence", Context.MODE_PRIVATE)
    private val disableMarker = File(context.noBackupFilesDir, "geofence-disabled")
    private val cipher = KeystoreCipher("homewatch_geofence_home")

    fun load(pairing: String?, boot: Int): RestoredHome {
        val json = runCatching { JSONObject(prefs.getString("state", null) ?: "{}") }
            .getOrElse { JSONObject() }
        val state = restoreState(json, pairing, boot, disableMarker.exists())
        val restored = restoreHome(state) {
            prefs.getString("home", null)?.let { encoded ->
                val decoded = JSONObject(cipher.decrypt(encoded))
                val latitude = decoded.getDouble("lat")
                val longitude = decoded.getDouble("lon")
                require(latitude in -90.0..90.0 && longitude in -180.0..180.0) { "Invalid home" }
                HomePoint(latitude, longitude)
            }
        }
        if (restored.home == null && restored.state.enabled) {
            return RestoredHome(restored.state.reset(enabled = false), null)
        }
        return restored
    }

    fun save(state: AutomationState, pairing: String?, boot: Int) {
        commit(prefs.edit().putString("state", encodeState(state, pairing, boot).toString()))
    }

    fun recordDisable() {
        // The marker lives outside shared_prefs so a failed state commit can still leave Auto off.
        disableMarker.createNewFile()
    }

    fun saveEnabled(state: AutomationState, pairing: String?, boot: Int) {
        save(state, pairing, boot)
        check(disableMarker.delete() || !disableMarker.exists()) { "Could not enable automation" }
    }

    fun saveHome(home: HomePoint?, state: AutomationState, pairing: String?, boot: Int) {
        val encrypted = home?.let {
            cipher.encrypt(JSONObject().put("lat", it.latitude).put("lon", it.longitude).toString())
        }
        commit(prefs.edit().putString("home", encrypted)
            .putString("state", encodeState(state, pairing, boot).toString()))
    }

    private fun commit(editor: android.content.SharedPreferences.Editor) {
        check(editor.commit()) { "Could not store automation settings" }
    }
}

private fun ArmBaseline.json() = JSONObject().put("instance", instanceId).put("rev", rev)
private fun JSONObject.baseline(key: String) = optJSONObject(key)?.let {
    ArmBaseline(it.getString("instance"), it.getLong("rev"))
}

internal fun encodeState(state: AutomationState, pairing: String?, boot: Int): JSONObject {
    val decision = state.decision
    return JSONObject().put("pairing", pairing).put("boot", boot)
        .put("generation", state.generation).put("enabled", state.enabled).put("radius", state.radius)
        .put("side", decision.side.name).put("paused", decision.paused)
        .put("firstSide", decision.candidate?.side?.name).put("firstNs", decision.candidate?.timeNs)
        .put("lastNs", decision.lastFixNs).put("renewalNs", decision.renewalAnchorNs)
        .put("delivered", state.outsideDelivered).put("outsideBaseline", state.outsideBaseline?.json())
        .put("result", state.result.name).put("resultTime", state.resultTimeMs)
        .put("ownedLease", state.ownedLease).put("lastConfirmed", state.lastConfirmed?.name)
        .put("lastLeaseStartOperationId", state.lastLeaseStartOperationId)
        .put("lastConfirmedMs", state.lastConfirmedMs)
        .put("unsupportedInstance", state.unsupportedInstance).put("acknowledged", state.acknowledgedArmed)
        .put("intent", state.intent?.let {
            JSONObject().put("action", it.action.name).put("baseline", it.baseline.json())
                .put("confirmedNs", it.confirmedNs).put("leaseId", it.leaseId)
                .put("attempts", it.attempts).put("operationId", it.operationId)
                .put("expectedOperationId", it.expectedOperationId)
        })
}

internal fun decodeState(json: JSONObject, base: AutomationState): AutomationState {
    val intent = json.optJSONObject("intent")?.let {
        val baseline = it.baseline("baseline") ?: return@let null
        ArmIntent(AutoAction.valueOf(it.getString("action")), baseline, it.getLong("confirmedNs"),
            if (it.isNull("leaseId")) null else it.getString("leaseId"),
            it.getInt("attempts"), if (it.isNull("operationId")) null else it.getString("operationId"),
            if (it.isNull("expectedOperationId")) null else it.getString("expectedOperationId"))
    }
    return base.copy(
        decision = DecisionState(Side.valueOf(json.getString("side")), json.getBoolean("paused"),
            if (json.isNull("firstSide")) null
            else Candidate(Side.valueOf(json.getString("firstSide")), json.getLong("firstNs")),
            json.getLong("lastNs"), json.getLong("renewalNs")),
        outsideDelivered = json.getBoolean("delivered"),
        outsideBaseline = json.baseline("outsideBaseline"), intent = intent,
        ownedLease = if (json.isNull("ownedLease")) null else json.getString("ownedLease"),
        lastLeaseStartOperationId = if (json.isNull("lastLeaseStartOperationId")) null
            else json.getString("lastLeaseStartOperationId"),
        lastConfirmed = if (json.isNull("lastConfirmed")) null else AutoResult.valueOf(json.getString("lastConfirmed")),
        lastConfirmedMs = json.optLong("lastConfirmedMs"),
        unsupportedInstance = if (json.isNull("unsupportedInstance")) null else json.getString("unsupportedInstance"),
        acknowledgedArmed = if (json.isNull("acknowledged")) null else json.getBoolean("acknowledged"),
        result = AutoResult.valueOf(json.getString("result")), resultTimeMs = json.getLong("resultTime"),
    )
}
