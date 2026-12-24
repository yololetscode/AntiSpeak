"""Full-duplex WebSocket voice session handling audio, VAD, STT, TTS, and barge-in."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import time
from typing import Any, Final

from fastapi import WebSocket

from server.antigravity_bridge import AntigravityBridge
from server.config import INPUT_SAMPLE_RATE
from server.speech_text import sanitize_for_speech
from server.stt import WhisperTranscriber
from server.tts import SpeechSynthesizer
from server.vad import VoiceActivityDetector

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.session")
MAX_TRANSCRIPT_HISTORY: Final[int] = 40


class VoiceSessionHub:
    """Tracks the active mobile voice session and coordinates audio I/O."""

    def __init__(
        self,
        stt: WhisperTranscriber,
        tts: SpeechSynthesizer,
        bridge: AntigravityBridge,
    ) -> None:
        self._stt = stt
        self._tts = tts
        self._bridge = bridge
        self._ws: WebSocket | None = None
        self._device_name: str = ""
        self._connected_at: float | None = None
        self._state: str = "idle"
        self._muted: bool = False
        self._ai_speaking: bool = False
        self._vad = VoiceActivityDetector()
        self._tts_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._history: deque[dict[str, Any]] = deque(maxlen=MAX_TRANSCRIPT_HISTORY)

    @property
    def is_connected(self) -> bool:
        """True when a paired Android client holds an active WebSocket."""
        return self._ws is not None

    def get_status(self) -> dict[str, Any]:
        """Return non-sensitive session telemetry for the loopback dashboard."""
        voice_state = self._tts.get_voice_state()
        active_voice = voice_state["active"]
        accel = self._stt.get_acceleration_state()
        return {
            "connected": self.is_connected,
            "deviceName": self._device_name if self.is_connected else None,
            "connectedAt": self._connected_at if self.is_connected else None,
            "state": self._state,
            "muted": self._muted,
            "conversationId": self._bridge.conversation_id,
            "bridgeMode": self._bridge.mode,
            "whisperDevice": accel["whisperDevice"],
            "gpuEnabled": accel["gpuEnabled"],
            "gpuAvailable": accel["gpuAvailable"],
            "ttsEngine": active_voice.get("engine", self._tts.engine),
            "voiceLabel": active_voice["voiceLabel"],
            "styleLabel": active_voice["styleLabel"],
            "history": list(self._history),
        }

    def get_acceleration_state(self) -> dict[str, object]:
        """Return Whisper GPU acceleration availability and active state."""
        return self._stt.get_acceleration_state()

    async def set_gpu_enabled(self, enabled: bool) -> dict[str, object]:
        """Toggle Whisper GPU acceleration and reload the STT model in a worker thread."""
        return await asyncio.to_thread(self._stt.set_gpu_enabled, enabled)

    def get_voice_state(self) -> dict[str, Any]:
        """Return installed voices, presets, and active voice configuration."""
        return self._tts.get_voice_state()

    async def update_voice_settings(
        self,
        voice_id: str,
        style_id: str = "natural",
        speed: float | None = None,
        expressiveness: float | None = None,
    ) -> dict[str, Any]:
        """Apply and persist updated voice character and style settings."""
        return await self._tts.update_voice_settings(
            voice_id=voice_id,
            style_id=style_id,
            speed=speed,
            expressiveness=expressiveness,
        )

    async def synthesize_preview_wav(
        self,
        text: str | None = None,
        voice_id: str | None = None,
        style_id: str | None = None,
        speed: float | None = None,
        expressiveness: float | None = None,
    ) -> bytes:
        """Synthesize a browser-playable WAV preview using the requested settings."""
        return await self._tts.synthesize_preview_wav(
            text=text,
            voice_id=voice_id,
            style_id=style_id,
            speed=speed,
            expressiveness=expressiveness,
        )

    def _record_turn(self, role: str, text: str) -> None:
        """Append a transcript entry to the bounded in-memory history."""
        self._history.append(
            {"role": role, "text": text, "ts": round(time.time(), 2)}
        )

    async def attach_websocket(self, ws: WebSocket, device_name: str) -> None:
        """Accept a new phone WebSocket, replacing any stale previous session."""
        if self._ws is not None:
            await self.cancel_tts()
            try:
                await self._ws.close(code=1000, reason="replaced")
            except Exception:
                pass
        self._ws = ws
        self._device_name = device_name
        self._connected_at = time.time()
        self._muted = False
        self._vad.reset()
        await self._set_state("listening")
        await self._send_json(
            {
                "type": "session_ready",
                "inputSampleRate": INPUT_SAMPLE_RATE,
                "ttsSampleRate": self._tts.sample_rate,
                "conversationId": self._bridge.conversation_id,
                "bridgeMode": self._bridge.mode,
            }
        )

    async def detach_websocket(self, ws: WebSocket) -> None:
        """Clean up state when the active WebSocket disconnects."""
        if self._ws is not ws:
            return
        await self.cancel_tts()
        self._ws = None
        self._connected_at = None
        self._ai_speaking = False
        self._state = "idle"
        self._vad.reset()

    async def _send_json(self, payload: dict[str, Any]) -> None:
        """Serialize and transmit a JSON control frame safely."""
        ws = self._ws
        if ws is None:
            return
        async with self._send_lock:
            try:
                await ws.send_text(json.dumps(payload))
            except Exception:
                pass

    async def _send_bytes(self, data: bytes) -> None:
        """Transmit raw PCM bytes to the active WebSocket."""
        ws = self._ws
        if ws is None:
            return
        async with self._send_lock:
            try:
                await ws.send_bytes(data)
            except Exception:
                pass

    async def _set_state(self, state: str) -> None:
        """Update and broadcast the current voice state to the overlay."""
        self._state = state
        await self._send_json({"type": "state", "state": state})

    async def handle_control(self, message: dict[str, Any]) -> None:
        """Process an incoming JSON control message from the Android app."""
        kind = str(message.get("type") or "")
        if kind == "ping":
            await self._send_json({"type": "pong", "ts": time.time()})
            return
        if kind == "mute":
            self._muted = bool(message.get("muted", False))
            self._vad.reset()
            await self._set_state("muted" if self._muted else "listening")
            return
        if kind == "barge_in":
            await self.cancel_tts()
            await self._set_state("listening")
            return
        if kind == "end_utterance":
            audio = self._vad.force_flush()
            if audio:
                asyncio.create_task(self._process_utterance(audio))
            return
        if kind == "attach":
            conv_id = str(message.get("conversationId") or "").strip()
            if conv_id:
                self._bridge.attach_conversation(conv_id)
            return
        if kind == "set_gpu":
            state = await self.set_gpu_enabled(bool(message.get("enabled", True)))
            await self._send_json({"type": "settings_updated", **state})

    async def handle_audio_frame(self, pcm_bytes: bytes) -> None:
        """Run VAD on an incoming 16 kHz PCM16 frame and handle speech events."""
        if self._muted or not pcm_bytes:
            return
        event = self._vad.process_frame(pcm_bytes, ai_speaking=self._ai_speaking)
        if event.kind == "speech_start":
            if event.barge_in:
                await self.cancel_tts()
            await self._set_state("user_speaking")
            return
        if event.kind == "utterance" and event.audio_bytes:
            asyncio.create_task(self._process_utterance(event.audio_bytes))

    async def _process_utterance(self, pcm_bytes: bytes) -> None:
        """Transcribe spoken audio and forward the text to Antigravity."""
        await self._set_state("thinking")
        try:
            transcript = await asyncio.to_thread(self._stt.transcribe_pcm16, pcm_bytes)
        except Exception as exc:
            LOGGER.warning("Transcription failed: %s", exc)
            await self._send_json({"type": "error", "message": "transcription_failed"})
            await self._set_state("listening")
            return
        if not transcript:
            await self._set_state("listening")
            return
        self._record_turn("user", transcript)
        await self._send_json({"type": "transcript", "role": "user", "text": transcript})
        result = await self._bridge.send_user_utterance(transcript)
        if result.get("status") == "standalone":
            await self.speak_text(f"I heard: {transcript}")
        elif result.get("status") == "error":
            await self._send_json({"type": "error", "message": result.get("message", "bridge_error")})
            await self._set_state("listening")

    async def cancel_tts(self) -> None:
        """Interrupt active TTS playback immediately and notify the phone."""
        task = self._tts_task
        self._tts_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._ai_speaking:
            self._ai_speaking = False
            await self._send_json({"type": "tts_cancel"})

    async def speak_text(self, text: str) -> None:
        """Sanitize text, record it, and stream synthesized PCM to the phone."""
        spoken = sanitize_for_speech(text)
        if not spoken:
            return
        self._record_turn("assistant", spoken)
        await self.cancel_tts()
        if not self.is_connected:
            LOGGER.debug("No phone connected; queued reply skipped")
            return
        await self._send_json({"type": "transcript", "role": "assistant", "text": spoken})
        self._tts_task = asyncio.create_task(self._stream_tts(spoken))

    async def _stream_tts(self, spoken: str) -> None:
        """Synthesize and stream PCM chunks over the active WebSocket."""
        self._ai_speaking = True
        await self._set_state("ai_speaking")
        try:
            sample_rate, chunks = await self._tts.synthesize_pcm_stream(spoken)
            await self._send_json(
                {
                    "type": "tts_start",
                    "sampleRate": sample_rate,
                    "encoding": "pcm_s16le",
                    "channels": 1,
                }
            )
            async for chunk in chunks:
                await self._send_bytes(chunk)
            await self._send_json({"type": "tts_end"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("TTS streaming failed: %s", exc)
            await self._send_json({"type": "error", "message": "tts_failed"})
        finally:
            self._ai_speaking = False
            if self.is_connected:
                next_state = "muted" if self._muted else "listening"
                await self._set_state(next_state)
