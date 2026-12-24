package com.antispeak.app.audio

/** Thread-safe generation gate dropping stale in-flight TTS chunks after barge-in or cancel. */
class PlaybackGate {
    private val lock = Any()
    private var generation = 0L
    private var accepting = true

    /** Re-enable chunk intake for a newly started TTS stream and return its generation token. */
    fun onStreamStart(): Long = synchronized(lock) {
        accepting = true
        generation
    }

    /** Return the active generation token if playback is accepting chunks, or null to drop. */
    fun acquireChunkGeneration(): Long? = synchronized(lock) {
        if (!accepting) return null
        generation
    }

    /** Advance the generation token so queued or in-flight chunks are dropped immediately. */
    fun invalidate(dropUntilNextStart: Boolean): Long = synchronized(lock) {
        if (dropUntilNextStart) accepting = false
        generation += 1L
        generation
    }

    /** Return true only when a dequeued chunk still matches the active playback stream. */
    fun isCurrent(chunkGeneration: Long): Boolean = synchronized(lock) {
        chunkGeneration == generation
    }
}
