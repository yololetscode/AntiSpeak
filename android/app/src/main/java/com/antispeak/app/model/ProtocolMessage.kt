package com.antispeak.app.model

import org.json.JSONObject

/** Metadata describing an available AntiSpeak APK update on the LAN server. */
data class ApkUpdateInfo(
    val versionCode: Int,
    val versionName: String,
    val sha256: String,
    val sizeBytes: Long,
)

/** Parsed server-to-client WebSocket control frames. */
sealed class ServerEvent {
    data class StateChanged(val state: VoiceState) : ServerEvent()
    data class SessionReady(
        val inputSampleRate: Int,
        val ttsSampleRate: Int,
        val latestApk: ApkUpdateInfo? = null,
    ) : ServerEvent()
    data class TtsStart(val sampleRate: Int) : ServerEvent()
    data object TtsEnd : ServerEvent()
    data object TtsCancel : ServerEvent()
    data class ApkUpdate(val info: ApkUpdateInfo) : ServerEvent()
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
    const val INPUT_MODE_ALWAYS_LISTENING: String = "always_listening"
    const val INPUT_MODE_PUSH_TO_TALK: String = "push_to_talk"

    /** Parse an APK metadata JSON object into ApkUpdateInfo when valid. */
    fun parseApkUpdateInfo(obj: JSONObject?): ApkUpdateInfo? {
        if (obj == null) return null
        val versionCode = obj.optInt("versionCode", 0)
        val versionName = obj.optString("versionName", "").trim()
        val sha256 = obj.optString("sha256", "").trim().lowercase()
        val sizeBytes = obj.optLong("sizeBytes", 0L)
        if (versionCode <= 0 || versionName.isEmpty() || sha256.isEmpty()) return null
        return ApkUpdateInfo(
            versionCode = versionCode,
            versionName = versionName,
            sha256 = sha256,
            sizeBytes = sizeBytes,
        )
    }

    /** Parse a raw JSON string received over the WebSocket into a ServerEvent. */
    fun parseServerEvent(rawJson: String): ServerEvent {
        val obj = runCatching { JSONObject(rawJson) }.getOrNull() ?: return ServerEvent.Ignored
        return when (obj.optString("type")) {
            "state" -> ServerEvent.StateChanged(VoiceState.fromWire(obj.optString("state")))
            "session_ready" -> ServerEvent.SessionReady(
                inputSampleRate = obj.optInt("inputSampleRate", INPUT_SAMPLE_RATE),
                ttsSampleRate = obj.optInt("ttsSampleRate", DEFAULT_TTS_SAMPLE_RATE),
                latestApk = parseApkUpdateInfo(obj.optJSONObject("latestApk")),
            )
            "tts_start" -> ServerEvent.TtsStart(obj.optInt("sampleRate", DEFAULT_TTS_SAMPLE_RATE))
            "tts_end" -> ServerEvent.TtsEnd
            "tts_cancel" -> ServerEvent.TtsCancel
            "apk_update" -> parseApkUpdateInfo(obj)?.let { ServerEvent.ApkUpdate(it) }
                ?: ServerEvent.Ignored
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

    /** Encode an input_mode control frame syncing Always-Listening vs Push-to-Talk. */
    fun encodeInputMode(pushToTalk: Boolean): String = JSONObject()
        .put("type", "input_mode")
        .put("mode", if (pushToTalk) INPUT_MODE_PUSH_TO_TALK else INPUT_MODE_ALWAYS_LISTENING)
        .toString()

    /** Encode a Push-to-Talk capture start frame. */
    fun encodePttStart(): String = JSONObject().put("type", "ptt_start").toString()

    /** Encode a Push-to-Talk capture end frame to transcribe buffered speech immediately. */
    fun encodePttEnd(): String = JSONObject().put("type", "ptt_end").toString()

    /** Encode a Push-to-Talk capture cancel frame (e.g., drag or double-tap menu). */
    fun encodePttCancel(): String = JSONObject().put("type", "ptt_cancel").toString()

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
