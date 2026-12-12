package dev.homewatch.geofence

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class GeofenceDecisionTest {
    private fun tick(s: Long) = s * 1_000_000_000
    private fun fix(s: Long, distance: Double, accuracy: Float = 10f, mock: Boolean = false) =
        Fix(tick(s), distance, accuracy, mock)

    @Test fun apiThirtyAndLaterWaitOutThePlatformLocationCache() {
        assertEquals(21_000L, nextFixDelayMillis(tick(10), tick(20), modern = true))
        assertEquals(0L, nextFixDelayMillis(tick(10), tick(42), modern = true))
        assertEquals(0L, nextFixDelayMillis(tick(10), tick(20), modern = false))
    }

    @Test fun crossRunConfirmationAndRenewal() {
        var state = DecisionState()
        fun sample(s: Long, distance: Double): AutoAction? {
            val result = GeofenceDecision.sample(state, fix(s, distance), tick(s), 150)
            state = result.state
            return result.action
        }
        assertNull(sample(10, 80.0))
        assertNull(sample(80, 80.0))
        assertEquals(Side.INSIDE, state.side)
        assertNull(sample(100, 200.0))
        assertEquals(AutoAction.ARM, sample(850, 200.0))
        assertNull(sample(860, 80.0))
        assertEquals(AutoAction.LEASE, sample(870, 80.0))
        assertNull(sample(1000, 80.0))
        assertNull(sample(1010, 80.0))
        assertNull(sample(2360, 80.0))
        assertEquals(AutoAction.RENEW, sample(2370, 80.0))
    }

    @Test fun invalidBandOppositeAndDuplicateBreakConfirmation() {
        val first = GeofenceDecision.sample(DecisionState(), fix(100, 200.0), tick(100), 150).state
        for (bad in listOf(
            fix(100, 200.0), fix(1, 200.0), fix(220, 200.0, mock = true),
            fix(220, 200.0, 76f), fix(220, 150.0), fix(220, 80.0),
        )) {
            val rejected = GeofenceDecision.sample(first, bad, tick(230), 150)
            assertNull(rejected.action)
            assertNull(rejected.state.candidate)
        }
        assertNull(GeofenceDecision.sample(first, fix(109, 200.0), tick(109), 150).action)
        assertNull(GeofenceDecision.sample(first, fix(1901, 200.0), tick(1901), 150).action)
    }

    @Test fun onlyAConfirmedTransitionReleasesManualPause() {
        val initial = DecisionState(side = Side.OUTSIDE, paused = true)
        fun check(distance: Double): DecisionResult {
            val first = GeofenceDecision.sample(initial, fix(10, distance), tick(10), 150)
            return GeofenceDecision.sample(first.state, fix(20, distance), tick(20), 150)
        }
        assertEquals(true, check(200.0).state.paused)
        assertEquals(false, check(80.0).state.paused)
        assertEquals(AutoAction.LEASE, check(80.0).action)
    }
}
