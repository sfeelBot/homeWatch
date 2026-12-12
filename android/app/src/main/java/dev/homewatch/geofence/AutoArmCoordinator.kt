package dev.homewatch.geofence

import dev.homewatch.network.ApiException
import dev.homewatch.network.ArmBaseline
import dev.homewatch.network.Lease
import dev.homewatch.network.Status
import java.io.IOException
import java.util.UUID

internal enum class AutoResult {
    NONE, PENDING, ARMED, DISARMED, RENEWED, EXPIRED, CONFLICT, UNREACHABLE,
    UPDATE_SERVER, REPAIR, NEEDS_PERMISSION, LOCATION_OFF, NO_FIX, HOME_UNREADABLE, SCHEDULING, STORAGE,
}

internal data class ArmIntent(
    val action: AutoAction,
    val baseline: ArmBaseline,
    val confirmedNs: Long,
    val leaseId: String? = null,
    val attempts: Int = 0,
    val operationId: String? = null,
    val expectedOperationId: String? = null,
)

internal data class AutomationState(
    val generation: Long = 0,
    val enabled: Boolean = false,
    val radius: Int = 150,
    val decision: DecisionState = DecisionState(),
    val outsideDelivered: Boolean = false,
    val outsideBaseline: ArmBaseline? = null,
    val intent: ArmIntent? = null,
    val unsupportedInstance: String? = null,
    val ownedLease: String? = null,
    val lastLeaseStartOperationId: String? = null,
    val lastConfirmed: AutoResult? = null,
    val lastConfirmedMs: Long = 0,
    val acknowledgedArmed: Boolean? = null,
    val result: AutoResult = AutoResult.NONE,
    val resultTimeMs: Long = 0,
) {
    fun reset(
        enabled: Boolean = this.enabled,
        radius: Int = this.radius,
        result: AutoResult = AutoResult.NONE,
    ) = AutomationState(generation + 1, enabled, radius,
        decision = DecisionState(paused = enabled && decision.paused), result = result)
}

internal interface AutomationApi {
    fun status(): Status
    fun apply(intent: ArmIntent): Lease?
}

internal class AutoArmCoordinator(
    initial: AutomationState,
    private val persist: (AutomationState) -> Unit,
    private val clock: () -> Long,
    private val wallClock: () -> Long = System::currentTimeMillis,
) {
    @Volatile var state = initial
        private set

    private val writes = Any()

    private fun save(next: AutomationState, commit: (AutomationState) -> Unit = persist) {
        if (next != state) {
            commit(next)
            state = next
        }
    }

    private fun AutomationState.result(value: AutoResult) =
        copy(result = value, resultTimeMs = wallClock())

    @Synchronized fun reset(
        enabled: Boolean = state.enabled,
        radius: Int = state.radius,
        result: AutoResult = AutoResult.NONE,
        commit: (AutomationState) -> Unit = persist,
    ) = save(state.reset(enabled, radius, result), commit)

    @Synchronized fun disable(
        cancelJobs: () -> Unit,
        result: AutoResult = AutoResult.NONE,
        commit: (AutomationState) -> Unit = persist,
    ) {
        state = state.reset(enabled = false, result = result)
        cancelJobs()
        try {
            commit(state)
        } catch (_: Exception) {
            state = state.result(AutoResult.STORAGE)
        }
    }

    @Synchronized fun sampleReading(
        generation: Long, reading: Result<Fix?>, status: Status?, cancelLeaseDelivery: () -> Unit = {},
    ): Boolean {
        val fix = reading.getOrNull()
        if (fix == null && reading.isSuccess) return false
        return sample(generation, fix, status, cancelLeaseDelivery)
    }

    @Synchronized fun problem(generation: Long, result: AutoResult) {
        if (state.generation != generation || !state.enabled) return
        save(if (result == AutoResult.REPAIR || result == AutoResult.UPDATE_SERVER) {
            state.copy(intent = null).result(result)
        } else if (result == AutoResult.SCHEDULING || state.intent == null &&
            state.result !in setOf(AutoResult.REPAIR, AutoResult.UPDATE_SERVER)) {
            state.result(result)
        } else state)
    }

    @Synchronized fun expirePending() {
        val queued = state.intent ?: return
        if (clock() - queued.confirmedNs !in 0 until MAX_FIX_AGE_NS) finish(queued, AutoResult.EXPIRED)
    }

    @Synchronized fun manualAccepted() {
        if (state.enabled) {
            save(state.copy(decision = state.decision.copy(paused = true, candidate = null),
                intent = null, lastLeaseStartOperationId = null, result = AutoResult.NONE, resultTimeMs = 0))
        }
    }

    fun <T> manual(write: () -> T): T = synchronized(writes) { write() }

    @Synchronized fun sample(
        generation: Long, fix: Fix?, status: Status?, cancelLeaseDelivery: () -> Unit = {},
    ): Boolean {
        val current = state
        if (!current.enabled || current.generation != generation || current.result == AutoResult.REPAIR) return false
        val now = clock()
        val decision = GeofenceDecision.sample(current.decision, fix, now, current.radius)
        var next = current.copy(decision = decision.state)
        if (decision.rejected && current.intent?.action in setOf(AutoAction.LEASE, AutoAction.RENEW)) {
            state = next.copy(intent = null).result(AutoResult.NO_FIX)
            cancelLeaseDelivery()
            // Restoration also drops any lease write that could not be removed from disk.
            runCatching { persist(state) }
            return false
        }
        if (!decision.confirmed) {
            save(next)
            if (decision.rejected) problem(generation, AutoResult.NO_FIX)
            return false
        }

        val outside = decision.state.side == Side.OUTSIDE
        if (!outside || current.decision.side != Side.OUTSIDE) {
            next = next.copy(outsideDelivered = false, outsideBaseline = null)
        }
        if (outside) {
            next = next.copy(ownedLease = null)
        }
        next = next.copy(intent = null)
        if (current.intent != null) next = next.result(AutoResult.EXPIRED)
        val action = decision.action ?: AutoAction.ARM.takeIf {
            outside && !next.outsideDelivered && !decision.state.paused
        }
        val baseline = status?.baseline
        val lease = status?.lease
        val previousExit = next.outsideBaseline
        val ownLeaseIntervened = previousExit != null && baseline != null &&
            baseline.instanceId == previousExit.instanceId &&
            current.lastLeaseStartOperationId != null &&
            status.leaseStartOperationId == current.lastLeaseStartOperationId &&
            baseline.rev - previousExit.rev in 1..(if (lease == null) 2 else 1)
        if (status != null && (baseline == null || baseline.instanceId == current.unsupportedInstance)) {
            next = next.result(AutoResult.UPDATE_SERVER)
        } else if (action != null) {
            next = when {
                baseline == null -> next.result(AutoResult.UNREACHABLE)
                action == AutoAction.ARM && previousExit != null &&
                    previousExit != baseline && !ownLeaseIntervened -> next.result(AutoResult.CONFLICT)
                action == AutoAction.LEASE && status?.armed != true -> next.result(AutoResult.CONFLICT)
                action == AutoAction.RENEW && (lease == null || lease.id != next.ownedLease) -> next.result(AutoResult.EXPIRED)
                else -> {
                    val intent = ArmIntent(action, baseline, now,
                        lease?.id.takeIf { action == AutoAction.RENEW },
                        operationId = if (action == AutoAction.ARM) null else UUID.randomUUID().toString(),
                        expectedOperationId = lease?.operationId.takeIf { action == AutoAction.RENEW })
                    next.copy(intent = intent,
                        outsideBaseline = baseline.takeIf { outside }).result(AutoResult.PENDING)
                }
            }
        }
        save(next)
        return true
    }

    // Only automatic and manual writes hold this lock. State changes can invalidate an intent during I/O.
    fun deliver(generation: Long, api: AutomationApi, ready: () -> Boolean): Boolean = synchronized(writes) {
        val attempt = synchronized(this) {
            val queued = state.intent ?: return false
            if (!valid(generation, queued, ready)) return false
            if (queued.attempts >= 3) {
                finish(queued, AutoResult.UNREACHABLE)
                return false
            }
            queued.copy(attempts = queued.attempts + 1).also {
                save(state.copy(intent = it, lastLeaseStartOperationId =
                    if (it.action == AutoAction.LEASE) it.operationId else state.lastLeaseStartOperationId))
            }
        }
        var sent = false
        try {
            if (attempt.attempts > 1 && reconcile(attempt, api.status())) return false
            if (!valid(generation, attempt, ready)) return false
            sent = true
            acknowledge(attempt, api.apply(attempt))
            false
        } catch (error: Exception) {
            if (terminalError(attempt, error)) return false
            if (sent && valid(generation, attempt, ready)) {
                try {
                    if (reconcile(attempt, api.status())) return false
                } catch (statusError: Exception) {
                    if (terminalError(attempt, statusError)) return false
                }
            }
            if (attempt.attempts == 3) {
                finish(attempt, AutoResult.UNREACHABLE)
                false
            } else valid(generation, attempt, ready)
        }
    }

    private fun terminalError(intent: ArmIntent, error: Exception): Boolean {
        val result = when ((error as? ApiException)?.statusCode) {
            401 -> AutoResult.REPAIR
            404 -> AutoResult.UPDATE_SERVER
            409 -> AutoResult.CONFLICT
            else -> if (error is IOException || error is ApiException) return false else AutoResult.UNREACHABLE
        }
        finish(intent, result)
        return true
    }

    @Synchronized fun valid(generation: Long, intent: ArmIntent, ready: () -> Boolean): Boolean {
        if (!state.enabled || state.decision.paused || generation != state.generation || state.intent != intent) {
            return false
        }
        if (clock() - intent.confirmedNs !in 0 until MAX_FIX_AGE_NS) {
            finish(intent, AutoResult.EXPIRED)
            return false
        }
        return ready() && state.intent == intent && state.generation == generation
    }

    private fun reconcile(intent: ArmIntent, status: Status): Boolean {
        val base = status.baseline
        val lease = status.lease
        if (base == null) {
            finish(intent, AutoResult.UPDATE_SERVER)
            return true
        }
        val acknowledged = base.instanceId == intent.baseline.instanceId && when (intent.action) {
            AutoAction.ARM -> status.armed && base.rev == intent.baseline.rev + 1
            AutoAction.LEASE -> !status.armed && lease != null && base.rev == intent.baseline.rev + 1 &&
                intent.operationId != null && lease.operationId == intent.operationId
            AutoAction.RENEW -> base == intent.baseline && lease?.id == intent.leaseId &&
                intent.operationId != null && lease?.operationId == intent.operationId
        }
        if (acknowledged) {
            acknowledge(intent, lease)
            return true
        }
        if (base != intent.baseline || intent.action == AutoAction.RENEW &&
            (lease?.id != intent.leaseId || lease?.operationId != intent.expectedOperationId)) {
            finish(intent, AutoResult.CONFLICT)
            return true
        }
        return false
    }

    private fun acknowledge(intent: ArmIntent, lease: Lease?) {
        finish(intent, when (intent.action) {
            AutoAction.ARM -> AutoResult.ARMED
            AutoAction.LEASE -> AutoResult.DISARMED
            AutoAction.RENEW -> AutoResult.RENEWED
        }, armed = intent.action == AutoAction.ARM, lease = lease?.id)
    }

    @Synchronized private fun finish(intent: ArmIntent, result: AutoResult, armed: Boolean? = null, lease: String? = null) {
        if (state.intent != intent) return
        save(state.copy(intent = null,
            ownedLease = when (armed) { true -> null; false -> lease; null -> state.ownedLease },
            lastConfirmed = if (armed == null) state.lastConfirmed else result,
            lastConfirmedMs = if (armed == null) state.lastConfirmedMs else wallClock(),
            outsideDelivered = state.outsideDelivered || armed == true,
            unsupportedInstance = intent.baseline.instanceId.takeIf { result == AutoResult.UPDATE_SERVER }
                ?: state.unsupportedInstance,
            acknowledgedArmed = armed ?: state.acknowledgedArmed).result(result))
    }
}
