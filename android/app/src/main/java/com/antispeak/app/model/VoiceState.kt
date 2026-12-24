package com.antispeak.app.model

/** Discrete visual and session states rendered by the floating AntiGravity ribbon. */
enum class VoiceState {
    CONNECTING,
    LISTENING,
    USER_SPEAKING,
    THINKING,
    AI_SPEAKING,
    MUTED,
    CLOSING;

    companion object {
        /** Map a server JSON state string into a VoiceState enum value. */
        fun fromWire(value: String?): VoiceState = when (value?.lowercase()) {
            "listening" -> LISTENING
            "user_speaking" -> USER_SPEAKING
            "thinking" -> THINKING
            "ai_speaking" -> AI_SPEAKING
            "muted" -> MUTED
            else -> CONNECTING
        }
    }
}
