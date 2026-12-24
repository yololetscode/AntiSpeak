package com.antispeak.app.audio

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceInfo
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread
import kotlin.math.min
import kotlin.math.sqrt

/** Full-duplex PCM audio engine with speakerphone routing, audio focus, and async playback. */
class VoiceAudioEngine(
    context: Context,
    private val onMicFrame: (ByteArray) -> Unit,
    private val onMicLevel: (Float) -> Unit,
    private val onSpeakerLevel: (Float) -> Unit,
) {
    private val audioManager = context.getSystemService(Context.AUDIO_SERVICE) as? AudioManager
    private var previousAudioMode: Int = AudioManager.MODE_NORMAL
    private var previousSpeakerphoneOn: Boolean = false
    private var audioFocusRequest: AudioFocusRequest? = null
    private var audioModeActive = false
    private var recorder: AudioRecord? = null
    private var recordThread: Thread? = null
    private var playbackThread: Thread? = null
    private var aec: AcousticEchoCanceler? = null
    private var ns: NoiseSuppressor? = null
    private var agc: AutomaticGainControl? = null
    private data class PlaybackChunk(val generation: Long, val pcm: ByteArray)

    private val trackLock = Any()
    private var track: AudioTrack? = null
    private var trackSampleRate: Int = 0
    private val playbackGate = PlaybackGate()
    private val playbackQueue = LinkedBlockingQueue<PlaybackChunk>(MAX_PLAYBACK_CHUNKS)

    @Volatile
    private var running = false

    @Volatile
    private var muted = false

    companion object {
        const val INPUT_SAMPLE_RATE = 16000
        const val FRAME_BYTES = 640 // 20 ms of 16 kHz mono PCM16.
        const val DEFAULT_OUTPUT_RATE = 22050
        private const val MIN_OUTPUT_RATE = 8000
        private const val MAX_OUTPUT_RATE = 48000
        private const val MAX_PLAYBACK_CHUNKS = 64
        private const val POLL_TIMEOUT_MS = 120L
    }

    /** Mute or unmute outgoing microphone frames. */
    fun setMuted(value: Boolean) {
        muted = value
        if (value) onMicLevel(0f)
    }

    /** Start full-duplex voice communication mode, microphone capture, and playback thread. */
    @SuppressLint("MissingPermission")
    fun start() {
        if (running) return
        val record = createAudioRecord() ?: return
        running = true
        audioManager?.let(::activateVoiceRouting)
        attachVoiceEffects(record.audioSessionId)
        recorder = record
        try {
            record.startRecording()
        } catch (_exc: IllegalStateException) {
            cleanupFailedStart(record)
            return
        }
        startPlaybackThread()
        recordThread = thread(name = "antispeak-mic") {
            val buffer = ByteArray(FRAME_BYTES)
            while (running) {
                val read = record.read(buffer, 0, buffer.size)
                if (read <= 0 || muted) continue
                val frame = if (read == buffer.size) buffer.copyOf() else buffer.copyOf(read)
                onMicLevel(computeNormalizedRms(frame))
                onMicFrame(frame)
            }
        }
    }

    @SuppressLint("MissingPermission")
    private fun createAudioRecord(): AudioRecord? {
        val minBuf = AudioRecord.getMinBufferSize(
            INPUT_SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(FRAME_BYTES * 4)
        val record = AudioRecord(
            MediaRecorder.AudioSource.VOICE_COMMUNICATION,
            INPUT_SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            minBuf,
        )
        if (record.state == AudioRecord.STATE_INITIALIZED) return record
        record.release()
        return null
    }

    private fun cleanupFailedStart(record: AudioRecord) {
        running = false
        record.release()
        recorder = null
        releaseEffects()
        audioManager?.let(::restoreAudioRouting)
    }

    private fun activateVoiceRouting(manager: AudioManager) {
        previousAudioMode = manager.mode
        requestVoiceAudioFocus(manager)
        manager.mode = AudioManager.MODE_IN_COMMUNICATION
        audioModeActive = true
        routeToSpeakerphone(manager)
    }

    private fun requestVoiceAudioFocus(manager: AudioManager) {
        val attributes = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
        val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
            .setAudioAttributes(attributes)
            .setWillPauseWhenDucked(false)
            .build()
        audioFocusRequest = request
        manager.requestAudioFocus(request)
    }

    private fun attachVoiceEffects(sessionId: Int) {
        if (AcousticEchoCanceler.isAvailable()) {
            aec = AcousticEchoCanceler.create(sessionId)?.apply { enabled = true }
        }
        if (NoiseSuppressor.isAvailable()) {
            ns = NoiseSuppressor.create(sessionId)?.apply { enabled = true }
        }
        if (AutomaticGainControl.isAvailable()) {
            agc = AutomaticGainControl.create(sessionId)?.apply { enabled = true }
        }
    }

    private fun releaseEffects() {
        aec?.release(); aec = null
        ns?.release(); ns = null
        agc?.release(); agc = null
    }

    @Suppress("DEPRECATION")
    private fun routeToSpeakerphone(manager: AudioManager) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val devices = manager.availableCommunicationDevices
            if (devices.any { isExternalHeadsetType(it.type) }) return
            val speaker = devices.firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_SPEAKER }
            if (speaker != null) {
                manager.setCommunicationDevice(speaker)
            }
            return
        }
        if (manager.isBluetoothScoOn || manager.isWiredHeadsetOn) return
        previousSpeakerphoneOn = manager.isSpeakerphoneOn
        manager.isSpeakerphoneOn = true
    }

    @Suppress("DEPRECATION")
    private fun restoreAudioRouting(manager: AudioManager) {
        if (audioModeActive) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                manager.clearCommunicationDevice()
            } else {
                manager.isSpeakerphoneOn = previousSpeakerphoneOn
            }
            manager.mode = previousAudioMode
            audioModeActive = false
        }
        audioFocusRequest?.let { manager.abandonAudioFocusRequest(it) }
        audioFocusRequest = null
    }

    private fun isExternalHeadsetType(deviceType: Int?): Boolean {
        return deviceType == AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
            deviceType == AudioDeviceInfo.TYPE_BLE_HEADSET ||
            deviceType == AudioDeviceInfo.TYPE_WIRED_HEADSET ||
            deviceType == AudioDeviceInfo.TYPE_WIRED_HEADPHONES ||
            deviceType == AudioDeviceInfo.TYPE_USB_HEADSET
    }

    private fun startPlaybackThread() {
        playbackQueue.clear()
        playbackThread = thread(name = "antispeak-speaker", isDaemon = true) {
            while (running) {
                val chunk = try {
                    playbackQueue.poll(POLL_TIMEOUT_MS, TimeUnit.MILLISECONDS)
                } catch (_exc: InterruptedException) {
                    break
                } ?: continue
                writePlaybackChunk(chunk)
            }
        }
    }

    private fun writePlaybackChunk(chunk: PlaybackChunk) {
        if (!playbackGate.isCurrent(chunk.generation)) return
        val activeTrack = synchronized(trackLock) {
            if (!playbackGate.isCurrent(chunk.generation)) return@synchronized null
            if (track == null) preparePlaybackLocked(DEFAULT_OUTPUT_RATE)
            track?.also { current ->
                if (current.playState != AudioTrack.PLAYSTATE_PLAYING) {
                    runCatching { current.play() }
                }
            }
        } ?: return
        runCatching { activeTrack.write(chunk.pcm, 0, chunk.pcm.size) }
        if (playbackGate.isCurrent(chunk.generation)) {
            onSpeakerLevel(computeNormalizedRms(chunk.pcm))
        }
    }

    /** Prepare or reconfigure the AudioTrack for incoming TTS PCM playback. */
    fun preparePlayback(sampleRate: Int = DEFAULT_OUTPUT_RATE) {
        synchronized(trackLock) {
            preparePlaybackLocked(sampleRate)
        }
        playbackGate.onStreamStart()
    }

    private fun preparePlaybackLocked(sampleRate: Int) {
        val targetRate = sampleRate.coerceIn(MIN_OUTPUT_RATE, MAX_OUTPUT_RATE)
        val existing = track
        if (existing != null && trackSampleRate == targetRate) {
            // Drop any residual buffered PCM left in a paused track before the new stream starts.
            if (existing.playState != AudioTrack.PLAYSTATE_PLAYING) {
                runCatching { existing.flush() }
            }
            return
        }
        releaseTrackLocked()
        val minBuf = AudioTrack.getMinBufferSize(
            targetRate,
            AudioFormat.CHANNEL_OUT_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(4096)

        val attributes = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
        val format = AudioFormat.Builder()
            .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
            .setSampleRate(targetRate)
            .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
            .build()

        track = AudioTrack.Builder()
            .setAudioAttributes(attributes)
            .setAudioFormat(format)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .setBufferSizeInBytes(minBuf * 2)
            .build()
            .apply { play() }
        trackSampleRate = targetRate
    }

    /** Enqueue a PCM16 TTS chunk without blocking the WebSocket reader thread. */
    fun playChunk(pcm: ByteArray) {
        if (!running || pcm.isEmpty()) return
        val generation = playbackGate.acquireChunkGeneration() ?: return
        val chunk = PlaybackChunk(generation, pcm)
        if (!playbackQueue.offer(chunk)) {
            playbackQueue.poll()
            playbackQueue.offer(chunk)
        }
    }

    /** Immediately clear queued TTS audio and pause/flush AudioTrack for barge-in. */
    fun flushPlayback(dropUntilNextStart: Boolean = false) {
        playbackGate.invalidate(dropUntilNextStart)
        playbackQueue.clear()
        synchronized(trackLock) {
            track?.let {
                runCatching {
                    it.pause()
                    it.flush()
                }
            }
        }
        onSpeakerLevel(0f)
    }

    private fun releaseTrackLocked() {
        track?.let {
            runCatching {
                it.stop()
                it.release()
            }
        }
        track = null
        trackSampleRate = 0
    }

    /** Stop capture and playback threads, release resources, and restore audio routing. */
    fun stop() {
        running = false
        playbackGate.invalidate(dropUntilNextStart = true)
        playbackQueue.clear()
        playbackThread?.interrupt()
        playbackThread?.join(300)
        playbackThread = null
        recordThread?.join(300)
        recordThread = null
        recorder?.let {
            runCatching {
                it.stop()
                it.release()
            }
        }
        recorder = null
        releaseEffects()
        synchronized(trackLock) { releaseTrackLocked() }
        audioManager?.let(::restoreAudioRouting)
        onMicLevel(0f)
        onSpeakerLevel(0f)
    }

    private fun computeNormalizedRms(pcm: ByteArray): Float {
        if (pcm.size < 2) return 0f
        var sumSquares = 0.0
        val sampleCount = pcm.size / 2
        var i = 0
        while (i + 1 < pcm.size) {
            val low = pcm[i].toInt() and 0xFF
            val high = pcm[i + 1].toInt() shl 8
            val sample = (low or high).toShort().toFloat() / 32768f
            sumSquares += (sample * sample).toDouble()
            i += 2
        }
        val rms = sqrt(sumSquares / sampleCount).toFloat()
        return min(1f, rms * 4.5f)
    }
}
