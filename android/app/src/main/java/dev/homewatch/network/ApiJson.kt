package dev.homewatch.network

import java.time.Instant
import org.json.JSONArray
import org.json.JSONObject

enum class CameraMode { STARTING, DEPTH, RGB }
enum class MicMode { ON }
enum class ApiState { UP, DOWN }
enum class EventKind { PERSON, VOICE }
enum class EventSource { DEPTH, RGB, AUDIO }

data class Status(
    val camera: CameraMode?,
    val mic: MicMode?,
    val armed: Boolean,
    val fps: Double,
    val api: ApiState,
)

data class Event(
    val id: Long,
    val timestamp: Instant,
    val kind: EventKind,
    val source: EventSource,
    val detail: Map<String, Any?>,
    val hasSnapshot: Boolean,
)

object ApiJson {
    fun parseStatus(json: JSONObject): Status = Status(
        camera = json.nullableEnum("camera", CameraMode.entries),
        mic = json.nullableEnum("mic", MicMode.entries),
        armed = json.getBoolean("armed"),
        fps = json.getDouble("fps"),
        api = json.requiredEnum("api", ApiState.entries),
    )

    fun parseEvents(json: JSONArray): List<Event> =
        List(json.length()) { parseEvent(json.getJSONObject(it)) }

    fun parseEvent(json: JSONObject): Event = Event(
        id = json.getLong("id"),
        timestamp = try {
            Instant.parse(json.getString("ts"))
        } catch (error: Exception) {
            throw IllegalArgumentException("Invalid event timestamp", error)
        },
        kind = json.requiredEnum("kind", EventKind.entries),
        source = json.requiredEnum("source", EventSource.entries),
        detail = json.getJSONObject("detail").toMap(),
        hasSnapshot = json.getBoolean("has_snapshot"),
    )

    private inline fun <reified T : Enum<T>> JSONObject.requiredEnum(
        name: String,
        values: List<T>,
    ): T = values.firstOrNull { it.name.equals(getString(name), ignoreCase = true) }
        ?: throw IllegalArgumentException("Unknown $name value")

    private inline fun <reified T : Enum<T>> JSONObject.nullableEnum(
        name: String,
        values: List<T>,
    ): T? = if (isNull(name)) null else requiredEnum(name, values)

    private fun JSONObject.toMap(): Map<String, Any?> = keys().asSequence().associateWith { key ->
        get(key).toKotlinValue()
    }

    private fun JSONArray.toList(): List<Any?> = List(length()) { get(it).toKotlinValue() }

    private fun Any.toKotlinValue(): Any? = when (this) {
        JSONObject.NULL -> null
        is JSONObject -> toMap()
        is JSONArray -> toList()
        else -> this
    }
}
