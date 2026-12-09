package dev.homewatch.network

import okio.Buffer
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test

class MjpegParserTest {
    @Test
    fun readsConsecutiveFramesAndClosingBoundary() {
        val stream = Buffer().writeUtf8(
            "--hwframe\r\nContent-Type: image/jpeg\r\nContent-Length: 3\r\n\r\n",
        ).write(byteArrayOf(1, 2, 3)).writeUtf8(
            "\r\n--hwframe\r\nX-Ignored: yes\r\ncontent-length: 2\r\n\r\n",
        ).write(byteArrayOf(4, 5)).writeUtf8("\r\n--hwframe--\r\n")
        val parser = MjpegParser("hwframe")

        assertArrayEquals(byteArrayOf(1, 2, 3), parser.nextFrame(stream))
        assertArrayEquals(byteArrayOf(4, 5), parser.nextFrame(stream))
        assertNull(parser.nextFrame(stream))
    }

    @Test
    fun rejectsMissingInvalidOrOversizedContentLength() {
        listOf(
            "--hwframe\r\nContent-Type: image/jpeg\r\n\r\n",
            "--hwframe\r\nContent-Length: nope\r\n\r\n",
            "--hwframe\r\nContent-Length: 10485761\r\n\r\n",
        ).forEach { input ->
            assertThrows(IllegalArgumentException::class.java) {
                MjpegParser("hwframe").nextFrame(Buffer().writeUtf8(input))
            }
        }
    }

    @Test
    fun rejectsTruncatedFrames() {
        val input = Buffer().writeUtf8("--hwframe\r\nContent-Length: 4\r\n\r\nabc")
        assertThrows(IllegalArgumentException::class.java) {
            MjpegParser("hwframe").nextFrame(input)
        }
    }
}
