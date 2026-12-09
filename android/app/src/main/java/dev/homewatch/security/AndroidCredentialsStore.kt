package dev.homewatch.security

import android.content.Context
import dev.homewatch.network.ServerUrl
import dev.homewatch.ui.CredentialsStore
import dev.homewatch.ui.SavedConnection

class AndroidCredentialsStore(
    context: Context,
    private val allowEmulator: Boolean,
) : CredentialsStore {
    private val preferences = context.getSharedPreferences(PREFERENCES_NAME, Context.MODE_PRIVATE)
    private val tokenStore = TokenStore(context)

    override fun load(): SavedConnection? {
        val rawUrl = preferences.getString(SERVER_URL_KEY, null) ?: return null
        val token = tokenStore.load() ?: return null
        return try {
            SavedConnection(ServerUrl.parse(rawUrl, allowEmulator), token)
        } catch (_: IllegalArgumentException) {
            clear()
            null
        }
    }

    override fun save(connection: SavedConnection) {
        tokenStore.save(connection.token)
        if (!preferences.edit().putString(SERVER_URL_KEY, connection.serverUrl.value).commit()) {
            tokenStore.clear()
            error("Could not store server URL")
        }
    }

    override fun clear() {
        tokenStore.clear()
        check(preferences.edit().remove(SERVER_URL_KEY).commit()) { "Could not clear server URL" }
    }

    private companion object {
        const val PREFERENCES_NAME = "connection"
        const val SERVER_URL_KEY = "server_url"
    }
}
