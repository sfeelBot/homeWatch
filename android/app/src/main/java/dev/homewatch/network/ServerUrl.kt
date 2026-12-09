package dev.homewatch.network

import java.net.URI

@JvmInline
value class ServerUrl private constructor(val value: String) {
    companion object {
        fun parse(input: String, allowEmulator: Boolean = false): ServerUrl {
            require(input == input.trim()) { "URL must not contain surrounding whitespace" }
            val uri = try {
                URI(input)
            } catch (error: Exception) {
                throw IllegalArgumentException("Invalid server URL", error)
            }
            require(uri.scheme == "http") { "Only http URLs are supported" }
            require(uri.rawUserInfo == null && uri.rawQuery == null && uri.rawFragment == null) {
                "URL must not contain user info, query, or fragment"
            }
            require(uri.rawPath.isNullOrEmpty() || uri.rawPath == "/") {
                "URL must not contain a path"
            }
            val host = requireNotNull(uri.host) { "Host must be a canonical IPv4 address" }
            val octets = host.split('.')
            require(octets.size == 4 && octets.all(::isCanonicalOctet)) {
                "Host must be a canonical IPv4 address"
            }
            val authority = Regex("${Regex.escape(host)}(?::([0-9]+))?")
                .matchEntire(requireNotNull(uri.rawAuthority))
                ?: throw IllegalArgumentException("Invalid host or port")
            val address = octets.map(String::toInt)
            val allowed = address[0] == 100 && address[1] in 64..127 ||
                address == listOf(127, 0, 0, 1) ||
                allowEmulator && address == listOf(10, 0, 2, 2)
            require(allowed) { "Host is outside the allowed network" }
            val port = authority.groupValues[1].ifEmpty { "8790" }.toIntOrNull()
            require(port in 1..65535) { "Port must be between 1 and 65535" }
            return ServerUrl("http://$host:$port")
        }

        private fun isCanonicalOctet(part: String): Boolean =
            part.isNotEmpty() &&
                part.all(Char::isDigit) &&
                (part == "0" || !part.startsWith('0')) &&
                part.toIntOrNull() in 0..255
    }
}
