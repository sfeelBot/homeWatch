package dev.homewatch

import org.junit.Assert.assertEquals
import org.junit.Test

class MainActivityTest {
    @Test
    fun launcherActivityUsesApplicationPackage() {
        assertEquals("dev.homewatch.MainActivity", MainActivity::class.java.name)
    }
}
