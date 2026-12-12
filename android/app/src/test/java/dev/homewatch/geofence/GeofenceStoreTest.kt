package dev.homewatch.geofence

import org.junit.Assert.*
import org.junit.Test

class GeofenceStoreTest {
    @Test fun brokenCiphertextClearsHomeAndAutomation() {
        val before = AutomationState(generation = 42, enabled = true)
        val after = restoreHome(before) { error("synthetic decryption failure") }
        assertNull(after.home)
        assertFalse(after.state.enabled)
        assertEquals(43L, after.state.generation)
        assertEquals(AutoResult.HOME_UNREADABLE, after.state.result)
    }
    @Test fun sameBootSerializationPreservesCandidateIntentAndPause() {
        val state = AutomationState(generation = 6, enabled = true,
            decision = DecisionState(Side.OUTSIDE, paused = true,
                candidate = Candidate(Side.INSIDE, 100), lastFixNs = 100),
            intent = ArmIntent(AutoAction.ARM, dev.homewatch.network.ArmBaseline("server", 6), 40))
        val json = org.json.JSONObject(encodeState(state, "pair", 3).toString())
        assertEquals(state, decodeState(json, AutomationState(generation = 6, enabled = true)))
    }
}
