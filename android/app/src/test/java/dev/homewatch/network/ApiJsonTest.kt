package dev.homewatch.network

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class ApiJsonTest {
    @Test
    fun parsesCompleteStatusAndNullableDevices() {
        val active = ApiJson.parseStatus(
            JSONObject("""{"camera":"depth","mic":"on","armed":true,"fps":12.5,"api":"up"}"""),
        )
        assertEquals(CameraMode.DEPTH, active.camera)
        assertEquals(MicMode.ON, active.mic)
        assertTrue(active.armed)
        assertEquals(12.5, active.fps, 0.0)
        assertEquals(ApiState.UP, active.api)

        val inactive = ApiJson.parseStatus(
            JSONObject("""{"camera":null,"mic":null,"armed":false,"fps":0,"api":"down"}"""),
        )
        assertNull(inactive.camera)
        assertNull(inactive.mic)
        assertFalse(inactive.armed)
    }

    @Test
    fun parsesEventsIncludingNestedDetail() {
        val events = ApiJson.parseEvents(
            JSONArray(
                """[{"id":7,"ts":"2026-12-10T01:02:03Z","kind":"person","source":"depth","detail":{"score":0.9,"zone":"door","flags":[true,null]},"has_snapshot":true}]""",
            ),
        )

        val event = events.single()
        assertEquals(7L, event.id)
        assertEquals("2026-12-10T01:02:03Z", event.timestamp.toString())
        assertEquals(EventKind.PERSON, event.kind)
        assertEquals(EventSource.DEPTH, event.source)
        assertEquals(0.9, (event.detail["score"] as Number).toDouble(), 0.0)
        assertEquals(listOf(true, null), event.detail["flags"])
        assertTrue(event.hasSnapshot)
    }

    @Test
    fun rejectsUnknownContractValuesAndInvalidTimestamps() {
        assertThrows(IllegalArgumentException::class.java) {
            ApiJson.parseStatus(JSONObject("""{"camera":"thermal","mic":null,"armed":true,"fps":1,"api":"up"}"""))
        }
        assertThrows(IllegalArgumentException::class.java) {
            ApiJson.parseEvent(
                JSONObject("""{"id":1,"ts":"not-a-time","kind":"voice","source":"audio","detail":{},"has_snapshot":false}"""),
            )
        }
    }

    @Test fun toleratesLegacyAndNullableAutomationStatus() {
        val json = JSONObject("{\"camera\":null,\"mic\":null,\"armed\":true,\"fps\":0,\"api\":\"up\"}")
        org.junit.Assert.assertNull(ApiJson.parseStatus(json).baseline)
        json.put("instance_id", JSONObject.NULL).put("arm_rev", JSONObject.NULL).put("lease", JSONObject.NULL)
        org.junit.Assert.assertNull(ApiJson.parseStatus(json).baseline)
        org.junit.Assert.assertNull(ApiJson.parseStatus(json).lease)
        json.put("instance_id", "instance").put("arm_rev", 4)
            .put("lease", JSONObject().put("lease_id", "active").put("expires_in_s", 100))
        assertEquals(ArmBaseline("instance", 4), ApiJson.parseStatus(json).baseline)
        assertEquals(Lease("active", 100), ApiJson.parseStatus(json).lease)
        json.getJSONObject("lease").put("operation_id", "renewal")
        json.put("lease_start_operation_id", "start")
        val status = ApiJson.parseStatus(json)
        assertEquals(Lease("active", 100, "renewal"), status.lease)
        assertEquals("start", status.leaseStartOperationId)
    }
}
