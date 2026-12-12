package dev.homewatch.geofence

internal const val SECOND_NS = 1_000_000_000L
internal const val MAX_FIX_AGE_NS = 120 * SECOND_NS
internal const val CONFIRM_WINDOW_NS = 30 * 60 * SECOND_NS
private const val RENEW_INTERVAL_NS = 25 * 60 * SECOND_NS

internal enum class Side { UNKNOWN, INSIDE, OUTSIDE }
internal enum class AutoAction { ARM, LEASE, RENEW }

internal data class Fix(val timeNs: Long, val distanceM: Double, val accuracyM: Float, val mock: Boolean) {
    fun qualifies(now: Long, maxAccuracy: Float, previous: Long): Boolean =
        !mock && timeNs > previous && timeNs <= now && now - timeNs <= MAX_FIX_AGE_NS &&
            accuracyM.isFinite() && accuracyM in 0f..maxAccuracy &&
            distanceM.isFinite() && distanceM >= 0
}

internal data class Candidate(val side: Side, val timeNs: Long)
internal data class DecisionState(
    val side: Side = Side.UNKNOWN,
    val paused: Boolean = false,
    val candidate: Candidate? = null,
    val lastFixNs: Long = -1,
    val renewalAnchorNs: Long = -1,
)

internal data class DecisionResult(
    val state: DecisionState,
    val action: AutoAction? = null,
    val confirmed: Boolean = false,
    val rejected: Boolean = false,
)

internal object GeofenceDecision {
    fun sample(state: DecisionState, fix: Fix?, now: Long, radius: Int): DecisionResult {
        if (fix == null || !fix.qualifies(now, minOf(radius / 2f, 100f), state.lastFixNs)) {
            return DecisionResult(state.copy(candidate = null), rejected = true)
        }
        val accepted = state.copy(lastFixNs = fix.timeNs)
        val side = when {
            fix.distanceM + fix.accuracyM < radius - 30 -> Side.INSIDE
            fix.distanceM - fix.accuracyM > radius + 30 -> Side.OUTSIDE
            else -> return DecisionResult(accepted.copy(candidate = null))
        }
        val first = state.candidate
        if (first == null || fix.timeNs - first.timeNs > CONFIRM_WINDOW_NS) {
            return DecisionResult(accepted.copy(candidate = Candidate(side, fix.timeNs)))
        }
        if (first.side != side) return DecisionResult(accepted.copy(candidate = null))
        if (fix.timeNs - first.timeNs < 10 * SECOND_NS) return DecisionResult(accepted)

        val changed = state.side != side
        val transitioned = changed && state.side != Side.UNKNOWN
        val paused = state.paused && !transitioned
        val action = when {
            paused -> null
            changed && side == Side.OUTSIDE -> AutoAction.ARM
            transitioned && side == Side.INSIDE -> AutoAction.LEASE
            side == Side.INSIDE && !changed &&
                fix.timeNs - state.renewalAnchorNs >= RENEW_INTERVAL_NS -> AutoAction.RENEW
            else -> null
        }
        val anchor = if (changed || action == AutoAction.RENEW) fix.timeNs else state.renewalAnchorNs
        return DecisionResult(accepted.copy(side = side, paused = paused, candidate = null,
            renewalAnchorNs = anchor), action, confirmed = true)
    }
}
