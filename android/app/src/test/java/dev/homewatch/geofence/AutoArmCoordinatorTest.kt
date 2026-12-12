package dev.homewatch.geofence

import dev.homewatch.network.ArmBaseline
import dev.homewatch.network.Status
import dev.homewatch.network.ApiState
import dev.homewatch.network.Lease
import java.io.IOException
import dev.homewatch.network.ApiException
import kotlinx.coroutines.runBlocking
import org.junit.Assert.*
import org.junit.Test

class AutoArmCoordinatorTest {
    private var disk = AutomationState(enabled = true)
    private var now = 0L
    private val baseline = ArmBaseline("instance", 0)
    private var status = Status(null, null, true, 0.0, ApiState.UP, baseline)
    private var writes = 0
    private val api = object : AutomationApi {
        override fun status() = status
        override fun apply(intent: ArmIntent): Lease? {
            writes++
            status = status.copy(armed = false, baseline = ArmBaseline("instance", 1),
                lease = Lease("lease", 3600, intent.operationId))
            throw IOException()
        }
    }
    private fun coordinator() = AutoArmCoordinator(disk, { disk = it }, { now })
    private fun sample(
        c: AutoArmCoordinator, s: Long, distance: Double, status: Status? = this.status, ageSeconds: Long = 0,
    ) {
        val time = s * SECOND_NS
        now = time + ageSeconds * SECOND_NS
        c.sample(disk.generation, Fix(time, distance, 10f, false), status)
    }

    @Test fun failedBaselineLeavesExitAvailableAndProcessDeathPreservesTransition() {
        val c = coordinator()
        sample(c, 10, 200.0, null)
        sample(c, 20, 200.0, null)
        assertNull(disk.intent)
        assertFalse(disk.outsideDelivered)
        val recreated = coordinator()
        sample(recreated, 900, 200.0)
        sample(recreated, 920, 200.0)
        assertEquals(AutoAction.ARM, disk.intent?.action)
        sample(recreated, 930, 80.0)
        sample(recreated, 940, 80.0)
        assertEquals(AutoAction.LEASE, disk.intent?.action)
        assertFalse(recreated.deliver(disk.generation, api) { true })
        assertEquals(1, writes)
        assertEquals(AutoResult.DISARMED, disk.result)
    }

    @Test fun generationAndManualPauseDropDelayedDelivery() {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        val generation = disk.generation
        c.manualAccepted()
        assertFalse(c.deliver(generation, api) { true })
        assertTrue(disk.decision.paused)
        c.reset(enabled = false)
        c.sample(generation, Fix(now, 80.0, 10f, false), status)
        assertEquals(Side.UNKNOWN, disk.decision.side)
        assertEquals(0, writes)
    }

    @Test fun expirationAndLegacyStatusNeverWrite() {
        val c = coordinator()
        sample(c, 10, 200.0, status.copy(baseline = null))
        sample(c, 20, 200.0, status.copy(baseline = null))
        assertEquals(AutoResult.UPDATE_SERVER, disk.result)
        assertNull(disk.intent)
        sample(c, 30, 200.0)
        sample(c, 40, 200.0)
        now += 120_000_000_000
        assertFalse(c.deliver(disk.generation, api) { true })
        assertEquals(0, writes)
    }

    @Test fun retriesRetainBaselineAndStopAtThreeAttempts() {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        val attempts = mutableListOf<ArmBaseline>()
        val offline = object : AutomationApi {
            override fun status() = status
            override fun apply(intent: ArmIntent): Lease? {
                attempts += intent.baseline
                throw IOException()
            }
        }
        assertTrue(c.deliver(disk.generation, offline) { true })
        assertTrue(c.deliver(disk.generation, offline) { true })
        assertFalse(c.deliver(disk.generation, offline) { true })
        assertEquals(List(3) { baseline }, attempts)
        assertNull(disk.intent)
    }

    @Test fun unverifiableRetryStillConsumesAnAttempt() {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        val offline = object : AutomationApi {
            override fun status(): Status = throw IOException()
            override fun apply(intent: ArmIntent): Lease? = throw IOException()
        }
        assertTrue(c.deliver(disk.generation, offline) { true })
        assertTrue(c.deliver(disk.generation, offline) { true })
        assertFalse(c.deliver(disk.generation, offline) { true })
        assertNull(disk.intent)
    }

    @Test fun updateRequiredAfterMissingRouteAndPreviousPairLeaseCannotRenew() {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        val missing = object : AutomationApi {
            override fun status() = status
            override fun apply(intent: ArmIntent): Lease? {
                throw dev.homewatch.network.ApiException(404, "missing")
            }
        }
        assertFalse(c.deliver(disk.generation, missing) { true })
        sample(c, 30, 200.0)
        sample(c, 40, 200.0)
        assertEquals(AutoResult.UPDATE_SERVER, disk.result)
        assertNull(disk.intent)

        c.reset()
        status = status.copy(armed = false, lease = Lease("other-lease", 3600))
        sample(c, 50, 80.0)
        sample(c, 60, 80.0)
        sample(c, 1560, 80.0)
        sample(c, 1570, 80.0)
        assertNull(disk.intent)
    }

    @Test fun changedPairOrHomeRejectsAlreadyQueuedLease() {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        sample(c, 30, 80.0)
        sample(c, 40, 80.0)
        val oldGeneration = disk.generation
        assertEquals(AutoAction.LEASE, disk.intent?.action)
        c.reset()
        assertFalse(c.deliver(oldGeneration, api) { true })
        assertEquals(0, writes)
    }

    private fun queueLease(c: AutoArmCoordinator, ageSeconds: Long = 0) {
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        sample(c, 30, 80.0)
        sample(c, 40, 80.0, ageSeconds = ageSeconds)
        assertEquals(AutoAction.LEASE, disk.intent?.action)
    }

    @Test fun leaseCommitsFirstFreshExitArms() = checkExitRace(leaseFirst = true)
    @Test fun exitCommitsFirstLateLeaseIsRejected() = checkExitRace(leaseFirst = false)
    @Test fun ownLeaseExpiryAllowsFreshExit() = checkExitRace(leaseFirst = true, expired = true)
    @Test fun manualWriteAfterOwnLeaseStillWins() = checkExitRace(leaseFirst = true, intervening = "manual")
    @Test fun restartAfterOwnLeaseStillWins() = checkExitRace(leaseFirst = true, intervening = "restart")

    private fun checkExitRace(leaseFirst: Boolean, expired: Boolean = false, intervening: String? = null) {
        val c = coordinator()
        queueLease(c)
        lateinit var lateStart: ArmIntent
        fun commitLease(intent: ArmIntent) {
            if (status.baseline != intent.baseline) throw ApiException(409, "stale")
            status = status.copy(armed = false, baseline = baseline.copy(rev = 1),
                lease = Lease("lease", 3600, intent.operationId), leaseStartOperationId = intent.operationId)
        }
        val racing = object : AutomationApi {
            override fun status() = status
            override fun apply(intent: ArmIntent): Lease? {
                if (intent.action == AutoAction.LEASE) {
                    lateStart = intent
                    sample(c, 50, 200.0)
                    sample(c, 60, 200.0)
                    if (leaseFirst) commitLease(intent)
                    throw IOException("ambiguous")
                }
                if (status.baseline != intent.baseline) throw ApiException(409, "stale")
                status = status.copy(armed = true, baseline = intent.baseline.copy(rev = intent.baseline.rev + 1),
                    lease = null, leaseStartOperationId = null)
                return null
            }
        }
        c.deliver(disk.generation, racing) { true }
        assertEquals(baseline, disk.intent?.baseline)
        c.deliver(disk.generation, racing) { true }
        if (!leaseFirst) {
            assertThrows(ApiException::class.java) { commitLease(lateStart) }
            assertTrue(status.armed)
            return
        }
        assertEquals(AutoResult.CONFLICT, disk.result)
        if (expired) status = status.copy(armed = true, baseline = baseline.copy(rev = 2), lease = null)
        if (intervening != null) status = status.copy(armed = false, lease = null, leaseStartOperationId = null,
            baseline = if (intervening == "manual") baseline.copy(rev = 2) else ArmBaseline("new", 0))
        sample(c, 70, 200.0)
        sample(c, 80, 200.0)
        if (intervening == null) {
            assertEquals(status.baseline, disk.intent?.baseline)
            c.deliver(disk.generation, racing) { true }
            assertTrue(status.armed)
        } else {
            assertNull(disk.intent)
            assertEquals(AutoResult.CONFLICT, disk.result)
        }
    }

    @Test fun rebootKeepsAcceptedManualPauseThroughFirstOutside() {
        val c = coordinator()
        queueLease(c)
        c.manualAccepted()
        disk = disk.copy(lastConfirmed = AutoResult.ARMED, lastConfirmedMs = 42)
        disk = restoreState(encodeState(disk, "pair", 3), "pair", 4)
        val rebooted = coordinator()
        assertEquals(Side.UNKNOWN, disk.decision.side)
        sample(rebooted, 10, 200.0)
        sample(rebooted, 20, 200.0)
        assertTrue(disk.decision.paused)
        assertEquals(42L, disk.lastConfirmedMs)
        assertNull(disk.intent)
    }

    @Test fun noDeliveryPreservesCandidateButProviderErrorClearsItAndReportsSafely() = runBlocking {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        c.deliver(disk.generation, object : AutomationApi {
            override fun status() = status
            override fun apply(intent: ArmIntent): Lease? = null
        }) { true }
        sample(c, 30, 80.0)
        c.sampleReading(disk.generation, readLocation<Fix> { null }, status)
        assertNotNull(disk.decision.candidate)
        val marker = "synthetic latitude=12." + "987654321"
        val failed = readLocation<Fix> { error(marker) }
        assertEquals("Location provider failed", failed.exceptionOrNull()?.message)
        c.sampleReading(disk.generation, failed, status)
        assertNull(disk.decision.candidate)
        val resource = dev.homewatch.ui.autoResultMessage(c.state.result)
        assertEquals(dev.homewatch.R.string.auto_no_fix, resource)
        val resources = java.io.File("src/main/res/values/strings.xml").readText()
        val message = Regex("""<string name="auto_no_fix">(.*?)</string>""").find(resources)!!.groupValues[1]
        assertFalse(message.contains(marker.substringAfter('=')))
        sample(c, 50, 80.0)
        assertEquals(Side.OUTSIDE, disk.decision.side)
        assertNull(disk.intent)
    }

    @Test fun failedDisableInhibitsQueuedLeaseEvenAfterProcessRecreation() {
        val c = coordinator()
        queueLease(c)
        val oldGeneration = disk.generation
        var cancelled = false
        c.disable(cancelJobs = {
            assertFalse(c.state.enabled)
            cancelled = true
        }, commit = {
            assertTrue(cancelled)
            throw IllegalStateException("Could not store automation settings")
        })
        assertTrue(cancelled)
        assertEquals(AutoResult.STORAGE, c.state.result)
        assertFalse(c.deliver(oldGeneration, api) { true })
        disk = restoreState(encodeState(disk, "pair", 3), "pair", 3)
        val recreated = coordinator()
        assertFalse(recreated.deliver(disk.generation, api) { true })
        assertNull(disk.intent)
        assertEquals(0, writes)
    }

    @Test fun providerFailureDropsQueuedLeaseStartOnNetworkRecovery() =
        checkProviderFailureDropsLeaseWrite(AutoAction.LEASE)

    @Test fun providerFailureDropsQueuedRenewalOnNetworkRecovery() =
        checkProviderFailureDropsLeaseWrite(AutoAction.RENEW)

    @Test fun mockFixDropsQueuedLeaseWritesOnNetworkRecovery() =
        checkRejectedFixDropsLeaseWrites { it.copy(mock = true) }

    @Test fun staleFixDropsQueuedLeaseWritesOnNetworkRecovery() =
        checkRejectedFixDropsLeaseWrites { it.copy(timeNs = it.timeNs - MAX_FIX_AGE_NS - 1) }

    @Test fun lowAccuracyDropsQueuedLeaseWritesOnNetworkRecovery() =
        checkRejectedFixDropsLeaseWrites { it.copy(accuracyM = 76f) }

    @Test fun invalidDistanceDropsQueuedLeaseWritesOnNetworkRecovery() =
        checkRejectedFixDropsLeaseWrites { it.copy(distanceM = Double.NaN) }

    private fun checkRejectedFixDropsLeaseWrites(reject: (Fix) -> Fix) {
        for (action in listOf(AutoAction.LEASE, AutoAction.RENEW)) {
            disk = AutomationState(enabled = true)
            status = Status(null, null, true, 0.0, ApiState.UP, baseline)
            checkProviderFailureDropsLeaseWrite(action) {
                // A stale reading can still be newer than the last accepted fix while the intent is fresh.
                now += 117 * SECOND_NS
                Result.success(reject(Fix(now, 80.0, 10f, false)))
            }
        }
    }

    private fun checkProviderFailureDropsLeaseWrite(
        action: AutoAction,
        reading: () -> Result<Fix?> = { Result.failure(IllegalStateException()) },
    ) {
        val c = coordinator()
        queueLease(c, ageSeconds = 5)
        if (action == AutoAction.RENEW) {
            c.deliver(disk.generation, api) { true }
            sample(c, 1540, 80.0)
            sample(c, 1550, 80.0, ageSeconds = 5)
        }
        assertEquals(action, disk.intent?.action)
        val queued = disk.intent!!
        val offline = object : AutomationApi {
            override fun status() = throw IOException()
            override fun apply(intent: ArmIntent): Lease? = throw IOException()
        }
        assertTrue(c.deliver(disk.generation, offline) { true })
        val writesBeforeRecovery = writes
        var cancelled = false
        c.sampleReading(disk.generation, reading(), status) {
            assertNull(c.state.intent)
            cancelled = true
        }
        val retry = c.deliver(disk.generation, api) { true }
        assertEquals(writesBeforeRecovery, writes)
        assertFalse(retry)
        assertTrue(cancelled)
        assertNull(disk.intent)
        assertEquals(AutoResult.NO_FIX, disk.result)
        assertFalse(c.valid(disk.generation, queued.copy(attempts = 1)) { true })
    }

    @Test fun failedAutoOffDropsQueuedArmAndBlocksArrivalAcrossRecreation() {
        val c = coordinator()
        sample(c, 10, 200.0)
        sample(c, 20, 200.0)
        assertEquals(AutoAction.ARM, disk.intent?.action)
        var disableRequested = false
        c.disable(cancelJobs = {}, commit = {
            disableRequested = true
            error("State write failed")
        })
        assertEquals(AutoResult.STORAGE, c.state.result)

        assertTrue(disableRequested)
        disk = restoreState(encodeState(disk, "pair", 3), "pair", 3, disableRequested = disableRequested)
        val recreated = coordinator()
        assertFalse(disk.enabled)
        assertNull(disk.intent)
        assertEquals(Side.UNKNOWN, disk.decision.side)
        assertFalse(recreated.deliver(disk.generation, api) { true })
        sample(recreated, 30, 80.0)
        sample(recreated, 40, 80.0)
        assertNull(disk.intent)
        assertEquals(0, writes)

        recreated.reset(enabled = true)
        sample(recreated, 50, 80.0)
        sample(recreated, 60, 80.0)
        assertEquals(Side.INSIDE, disk.decision.side)
        assertNull(disk.intent)
    }

    @Test fun delayedStatusWithUnchangedRenewalOperationKeepsRetry() {
        val c = coordinator()
        queueLease(c)
        c.deliver(disk.generation, api) { true }
        sample(c, 1540, 80.0)
        sample(c, 1550, 80.0)
        assertEquals(AutoAction.RENEW, disk.intent?.action)
        val delayed = object : AutomationApi {
            override fun status(): Status {
                now += 10 * SECOND_NS
                return status
            }
            override fun apply(intent: ArmIntent): Lease? = throw IOException("lost renewal")
        }
        assertTrue(c.deliver(disk.generation, delayed) { true })
        assertEquals(AutoAction.RENEW, disk.intent?.action)
        val renewed = status.copy(lease = status.lease!!.copy(operationId = disk.intent!!.operationId))
        val committed = object : AutomationApi {
            override fun status() = renewed
            override fun apply(intent: ArmIntent): Lease? = error("Already renewed")
        }
        assertFalse(c.deliver(disk.generation, committed) { true })
        assertEquals(AutoResult.RENEWED, disk.result)
    }
}
