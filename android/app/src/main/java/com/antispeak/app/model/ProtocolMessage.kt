package com.antispeak.app.model

import org.json.JSONObject

/** Parsed server-to-client WebSocket control frames. */
sealed class ServerEvent {
    data class StateChanged(val state: VoiceState) : ServerEvent()
    data class SessionReady(val inputSampleRate: Int, val ttsSampleRate: Int) : ServerEvent()
    data class TtsStart(val sampleRate: Int) : ServerEvent()
    data object TtsEnd : ServerEvent()
    data object TtsCancel : ServerEvent()
    data class ErrorNotice(val message: String) : ServerEvent()
    data object Ignored : ServerEvent()
}

/** Parsed antispeak://pair deep-link values. */
data class PairingDeepLink(
    val host: String,
    val port: Int,
    val code: String,
    val fingerprint: String,
)

/** Encodes and decodes JSON control frames for the AntiSpeak WebSocket protocol. */
object ProtocolMessage {
    const val DEFAULT_LAN_PORT: Int = 8765
    const val DEFAULT_TTS_SAMPLE_RATE: Int = 22050
    const val INPUT_SAMPLE_RATE: Int = 16000

    /** Parse a raw JSON string received over the WebSocket into a ServerEvent. */
    fun parseServerEvent(rawJson: String): ServerEvent {
        val obj = runCatching { JSONObject(rawJson) }.getOrNull() ?: return ServerEvent.Ignored
        return when (obj.optString("type")) {
            "state" -> ServerEvent.StateChanged(VoiceState.fromWire(obj.optString("state")))
            "session_ready" -> ServerEvent.SessionReady(
                inputSampleRate = obj.optInt("inputSampleRate", INPUT_SAMPLE_RATE),
                ttsSampleRate = obj.optInt("ttsSampleRate", DEFAULT_TTS_SAMPLE_RATE),
            )
            "tts_start" -> ServerEvent.TtsStart(obj.optInt("sampleRate", DEFAULT_TTS_SAMPLE_RATE))
            "tts_end" -> ServerEvent.TtsEnd
            "tts_cancel" -> ServerEvent.TtsCancel
            "error" -> ServerEvent.ErrorNotice(obj.optString("message", "unknown_error"))
            else -> ServerEvent.Ignored
        }
    }

    /** Encode a mute toggle frame sent to the server. */
    fun encodeMute(muted: Boolean): String = JSONObject()
        .put("type", "mute")
        .put("muted", muted)
        .toString()

    /** Encode a barge-in interrupt frame sent to cancel active TTS playback. */
    fun encodeBargeIn(): String = JSONObject().put("type", "barge_in").toString()

    /** Encode a keepalive ping frame. */
    fun encodePing(): String = JSONObject().put("type", "ping").toString()

    /** Parse an antispeak://pair?host=...&port=...&code=...&fp=... URI string. */
    fun parsePairingUri(raw: String): PairingDeepLink? {
        val trimmed = raw.trim()
        if (!trimmed.startsWith("antispeak://pair?")) return null
        val query = trimmed.substringAfter("?", "")
        val params = query.split("&").mapNotNull { part ->
            val idx = part.indexOf('=')
            if (idx <= 0) return@mapNotNull null
            val key = part.substring(0, idx)
            val value = java.net.URLDecoder.decode(part.substring(idx + 1), Charsets.UTF_8.name())
            key to value
        }.toMap()
        val host = params["host"]?.trim().orEmpty()
        val code = params["code"]?.trim().orEmpty()
        if (host.isEmpty() || code.isEmpty()) return null
        val port = params["port"]?.toIntOrNull() ?: DEFAULT_LAN_PORT
        val fp = params["fp"]?.trim().orEmpty()
        return PairingDeepLink(host = host, port = port, code = code, fingerprint = fp)
    }
}
