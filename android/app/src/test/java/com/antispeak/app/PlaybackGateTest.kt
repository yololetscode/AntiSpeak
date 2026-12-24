package com.antispeak.app

import com.antispeak.app.audio.PlaybackGate
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Unit tests for PlaybackGate barge-in and stale-chunk dropping behavior. */
class PlaybackGateTest {
    @Test
    fun dropsInFlightChunksAfterBargeInUntilNextTtsStart() {
        val gate = PlaybackGate()
        val initialGen = gate.acquireChunkGeneration()
        assertNotNull(initialGen)
        assertTrue(gate.isCurrent(initialGen!!))

        // Invalidate on tap-to-barge-in or tts_cancel: old dequeued chunks and new chunks drop.
        val invalidatedGen = gate.invalidate(dropUntilNextStart = true)
        assertFalse(gate.isCurrent(initialGen))
        assertNull(gate.acquireChunkGeneration())

        // Next tts_start re-enables intake on the advanced generation token.
        val resumedGen = gate.onStreamStart()
        assertEquals(invalidatedGen, resumedGen)
        assertEquals(resumedGen, gate.acquireChunkGeneration())
        assertTrue(gate.isCurrent(resumedGen))
    }

    @Test
    fun invalidateWithoutDropStillRejectsPreviouslyDequeuedChunk() {
        val gate = PlaybackGate()
        val oldGen = gate.acquireChunkGeneration()!!
        val nextGen = gate.invalidate(dropUntilNextStart = false)
        assertFalse(gate.isCurrent(oldGen))
        assertEquals(nextGen, gate.acquireChunkGeneration())
    }
}
