package dev.homewatch.network

class ReconnectBackoff {
    private var nextDelayMillis = INITIAL_DELAY_MILLIS

    fun nextDelayMillis(): Long = nextDelayMillis.also {
        nextDelayMillis = (nextDelayMillis * 2).coerceAtMost(MAX_DELAY_MILLIS)
    }

    fun reset() {
        nextDelayMillis = INITIAL_DELAY_MILLIS
    }

    private companion object {
        const val INITIAL_DELAY_MILLIS = 1_000L
        const val MAX_DELAY_MILLIS = 60_000L
    }
}
