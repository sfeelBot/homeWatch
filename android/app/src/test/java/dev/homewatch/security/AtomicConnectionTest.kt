package dev.homewatch.security

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class AtomicConnectionTest {
    @Test fun failedMigrationReturnsLegacyPairAndRetriesUntilDurable() {
        var cachedPair: String? = null
        var durablePair: String? = null
        var legacyUrl: String? = "http://127.0.0.1:8790"
        var legacyToken: String? = "fixture-key"
        var failWrite = true
        fun store() = AndroidCredentialsStore(
            false,
            AtomicConnection({ cachedPair }, {
                cachedPair = it
                check(!failWrite) { "Disk write failed after updating the preferences cache" }
                durablePair = it
            }, { "encrypted-$it" }, { it.removePrefix("encrypted-") }),
            { legacyUrl }, { legacyToken }, {
                legacyUrl = null
                legacyToken = null
            },
        )

        val loaded = store().load()
        assertNotNull(loaded)
        val fallback = loaded!!
        assertEquals(legacyUrl, fallback.serverUrl.value)
        assertEquals(legacyToken, fallback.token)
        assertNull(durablePair)
        assertNotNull(legacyToken)

        failWrite = false
        legacyToken = "other-fixture-key"
        val migrated = store().load()!!
        assertEquals(fallback.serverUrl, migrated.serverUrl)
        assertEquals(fallback.token, migrated.token)
        assertEquals(fallback.pairingId, migrated.pairingId)
        assertNotNull(durablePair)
        assertNull(legacyUrl)
        assertNull(legacyToken)
    }

    @Test fun interruptionBeforeSingleReplaceKeepsThePreviousPair() {
        var disk: String? = null
        val store = AtomicConnection({ disk }, { disk = it }, { "encrypted-$it" }, { it.removePrefix("encrypted-") })
        store.save("first-url", "first-key", "first-id")
        val old = store.load()
        val interrupted = AtomicConnection({ disk }, { error("interrupted") }, { "encrypted-$it" }, { it })
        runCatching { interrupted.save("next-url", "next-key", "next-id") }
        assertEquals(old, store.load())
        store.save("next-url", "next-key", "next-id")
        assertEquals(listOf("next-url", "next-key", "next-id"), store.load())
    }
}
