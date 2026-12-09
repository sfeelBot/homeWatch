package dev.homewatch.network

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class ServerUrlTest {
    @Test
    fun acceptsTailscaleLoopbackAndDebugEmulatorAddresses() {
        assertEquals("http://100.64.0.1:8790", ServerUrl.parse("http://100.64.0.1").value)
        assertEquals("http://100.127.255.254:9000", ServerUrl.parse("http://100.127.255.254:9000/").value)
        assertEquals("http://127.0.0.1:8790", ServerUrl.parse("http://127.0.0.1/").value)
        assertEquals("http://10.0.2.2:8790", ServerUrl.parse("http://10.0.2.2", allowEmulator = true).value)
    }

    @Test
    fun rejectsAddressesOutsideTheAllowlist() {
        listOf(
            "https://100.64.0.1",
            "http://100.63.255.255",
            "http://100.128.0.0",
            "http://127.0.0.2",
            "http://10.0.2.2",
            "http://example.com",
        ).forEach { input ->
            assertThrows(input, IllegalArgumentException::class.java) { ServerUrl.parse(input) }
        }
    }

    @Test
    fun rejectsAmbiguousOrNonCanonicalUrls() {
        listOf(
            "http://user@100.64.0.1",
            "http://100.064.0.1",
            "http://0x64400001",
            "http://1681915905",
            "http://100.64.0.1/path",
            "http://100.64.0.1//",
            "http://100.64.0.1?token=x",
            "http://100.64.0.1#fragment",
            "http://100.64.0.1:0",
            "http://100.64.0.1:65536",
            "http://100.64.0.1:",
            "http://100.64.0.1:+80",
            "http://100.64.0.1:port",
        ).forEach { input ->
            assertThrows(input, IllegalArgumentException::class.java) { ServerUrl.parse(input) }
        }
    }
}
