package com.antispeak.app

import com.antispeak.app.model.ProtocolMessage
import com.antispeak.app.model.ServerEvent
import com.antispeak.app.model.VoiceState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Unit tests for WebSocket protocol encoding and decoding. */
class ProtocolMessageTest {
    @Test
    fun parsesStateChangedFrame() {
        val event = ProtocolMessage.parseServerEvent("""{"type":"state","state":"ai_speaking"}""")
        assertTrue(event is ServerEvent.StateChanged)
        assertEquals(VoiceState.AI_SPEAKING, (event as ServerEvent.StateChanged).state)
    }

    @Test
    fun parsesTtsStartWithSampleRate() {
        val event = ProtocolMessage.parseServerEvent("""{"type":"tts_start","sampleRate":22050}""")
        assertTrue(event is ServerEvent.TtsStart)
        assertEquals(22050, (event as ServerEvent.TtsStart).sampleRate)
    }

    @Test
    fun encodesMuteAndBargeInFrames() {
        assertTrue(ProtocolMessage.encodeMute(true).contains("\"muted\":true"))
        assertTrue(ProtocolMessage.encodeBargeIn().contains("\"barge_in\""))
    }

    @Test
    fun encodesPushToTalkAndInputModeFrames() {
        val pttMode = ProtocolMessage.encodeInputMode(pushToTalk = true)
        val alwaysMode = ProtocolMessage.encodeInputMode(pushToTalk = false)
        assertTrue(pttMode.contains("\"input_mode\""))
        assertTrue(pttMode.contains("\"push_to_talk\""))
        assertTrue(alwaysMode.contains("\"always_listening\""))
        assertTrue(ProtocolMessage.encodePttStart().contains("\"ptt_start\""))
        assertTrue(ProtocolMessage.encodePttEnd().contains("\"ptt_end\""))
        assertTrue(ProtocolMessage.encodePttCancel().contains("\"ptt_cancel\""))
    }
}
