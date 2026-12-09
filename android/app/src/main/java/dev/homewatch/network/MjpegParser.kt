package dev.homewatch.network

import java.io.EOFException
import okio.BufferedSource

class MjpegParser(boundary: String) {
    private val boundaryLine = "--${boundary.also { require(it.isNotBlank() && '\r' !in it && '\n' !in it) }}"

    fun nextFrame(source: BufferedSource): ByteArray? = try {
        when (val line = source.readUtf8LineStrict()) {
            "$boundaryLine--" -> null
            boundaryLine -> readPart(source)
            else -> throw IllegalArgumentException("Unexpected multipart boundary: $line")
        }
    } catch (error: EOFException) {
        throw IllegalArgumentException("Truncated MJPEG stream", error)
    }

    private fun readPart(source: BufferedSource): ByteArray {
        var contentLength: Long? = null
        while (true) {
            val line = source.readUtf8LineStrict()
            if (line.isEmpty()) break
            val separator = line.indexOf(':')
            require(separator > 0) { "Malformed multipart header" }
            if (line.substring(0, separator).equals("Content-Length", ignoreCase = true)) {
                contentLength = line.substring(separator + 1).trim().toLongOrNull()
            }
        }
        val length = requireNotNull(contentLength) { "Missing Content-Length" }
        require(length in 0..MAX_FRAME_BYTES) { "Invalid Content-Length" }
        val frame = source.readByteArray(length)
        require(source.readUtf8(2) == "\r\n") { "Missing frame terminator" }
        return frame
    }

    private companion object {
        const val MAX_FRAME_BYTES = 10L * 1024 * 1024
    }
}
