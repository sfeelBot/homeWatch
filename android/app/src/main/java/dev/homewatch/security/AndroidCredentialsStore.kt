package dev.homewatch.security

import android.content.Context
import android.content.SharedPreferences
import androidx.core.content.edit
import dev.homewatch.network.ServerUrl
import dev.homewatch.ui.CredentialsStore
import dev.homewatch.ui.SavedConnection
import org.json.JSONArray

internal class AtomicConnection(
    private val read: () -> String?,
    private val replace: (String) -> Unit,
    private val encrypt: (String) -> String,
    private val decrypt: (String) -> String,
) {
    fun hasPair() = read() != null

    fun load(): List<String>? = read()?.takeIf(String::isNotEmpty)?.let { value ->
        val fields = JSONArray(value)
        listOf(fields.getString(0), decrypt(fields.getString(1)), fields.getString(2))
    }

    fun save(url: String, token: String, id: String) {
        replace(JSONArray().put(url).put(encrypt(token)).put(id).toString())
    }

    fun clear() = replace("")
}

class AndroidCredentialsStore internal constructor(
    private val allowEmulator: Boolean,
    private val connection: AtomicConnection,
    private val readLegacyUrl: () -> String?,
    private val readLegacyToken: () -> String?,
    private val clearLegacy: () -> Unit,
) : CredentialsStore {
    constructor(context: Context, allowEmulator: Boolean) : this(
        allowEmulator, context.getSharedPreferences("connection", Context.MODE_PRIVATE), TokenStore(context),
    )

    private constructor(
        allowEmulator: Boolean, preferences: SharedPreferences, tokenStore: TokenStore,
    ) : this(
        allowEmulator,
        AtomicConnection({ preferences.getString("pair", null) }, { value ->
            check(preferences.edit().putString("pair", value).commit()) {
                "Could not store connection"
            }
        }, tokenStore.cipher::encrypt, tokenStore.cipher::decrypt),
        { preferences.getString("server_url", null) }, tokenStore::load, {
            tokenStore.clear()
            preferences.edit(commit = true) { remove("server_url") }
        },
    )

    override fun load(): SavedConnection? = synchronized(lock) {
        try {
            val legacyUrl = readLegacyUrl()
            val saved = if (connection.hasPair()) {
                val (url, token, id) = connection.load() ?: return null
                SavedConnection(ServerUrl.parse(url, allowEmulator), token, id)
            } else {
                val url = ServerUrl.parse(legacyUrl ?: return null, allowEmulator)
                SavedConnection(url, readLegacyToken() ?: return null)
            }
            // A failed commit can update the cached pair. Keep the legacy URL until the pair is durable.
            if (legacyUrl != null) runCatching {
                save(saved)
                clearLegacy()
            }
            saved
        } catch (_: Exception) {
            null
        }
    }

    override fun save(connection: SavedConnection) = synchronized(lock) {
        this.connection.save(connection.serverUrl.value, connection.token, connection.pairingId)
    }

    override fun clear() = synchronized(lock) {
        connection.clear()
        clearLegacy()
    }

    private companion object {
        val lock = Any()
    }
}
