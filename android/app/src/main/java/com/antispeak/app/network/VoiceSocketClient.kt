package com.antispeak.app.network

import android.os.Handler
import android.os.Looper
import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.model.ServerEvent
import com.antispeak.app.security.PairedConfig
import com.antispeak.app.security.PinnedTlsFactory
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString

/** Manages the pinned WSS voice session with automatic exponential backoff reconnect. */
class VoiceSocketClient(
    private val config: PairedConfig,
    private val onConnected: () -> Unit,
    private val onDisconnected: () -> Unit,
    private val onEvent: (ServerEvent) -> Unit,
    private val onAudioChunk: (ByteArray) -> Unit,
) {
    private val client = PinnedTlsFactory.createClient(config.tlsFingerprint)
    private val mainHandler = Handler(Looper.getMainLooper())
    private var socket: WebSocket? = null
    private var closing = false
    private var retryDelayMs = INITIAL_RETRY_MS

    companion object {
        private const val INITIAL_RETRY_MS = 1000L
        private const val MAX_RETRY_MS = 10000L
    }

    /** Open the authenticated WebSocket connection to the AntiSpeak LAN server. */
    fun connect() {
        closing = false
        val request = Request.Builder()
            .url("wss://${config.host}:${config.port}/api/v1/ws")
            .header("Authorization", "Bearer ${config.token}")
            .build()

        socket = client.newWebSocket(
            request,
            object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    retryDelayMs = INITIAL_RETRY_MS
                    onConnected()
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    onEvent(ProtocolMessage.parseServerEvent(text))
                }

                override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                    onAudioChunk(bytes.toByteArray())
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    handleDisconnect()
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    handleDisconnect()
                }
            },
        )
    }

    private fun handleDisconnect() {
        onDisconnected()
        if (closing) return
        val delay = retryDelayMs
        retryDelayMs = (retryDelayMs * 2).coerceAtMost(MAX_RETRY_MS)
        mainHandler.postDelayed({ if (!closing) connect() }, delay)
    }

    /** Send a raw 16 kHz mono PCM16 audio frame to the server. */
    fun sendAudioFrame(pcm: ByteArray): Boolean =
        socket?.send(pcm.toByteString(0, pcm.size)) ?: false

    /** Send a JSON control message (mute, barge_in, ping) to the server. */
    fun sendControl(json: String): Boolean = socket?.send(json) ?: false

    /** Close the WebSocket permanently and cancel any scheduled reconnects. */
    fun close() {
        closing = true
        mainHandler.removeCallbacksAndMessages(null)
        socket?.close(1000, "overlay_closed")
        socket = null
    }
}
