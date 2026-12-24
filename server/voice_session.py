"""Full-duplex WebSocket voice session handling audio, VAD, STT, TTS, pacing, and thinking UX."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
import time
from typing import Any, Final

from fastapi import WebSocket

from server.antigravity_bridge import AntigravityBridge
from server.config import (
    INPUT_FRAME_BYTES,
    INPUT_FRAME_MS,
    INPUT_SAMPLE_RATE,
    INPUT_SAMPLE_WIDTH,
    THINKING_AMBIENT_DELAY_SECONDS,
    THINKING_ESTIMATE_WAIT_SECONDS,
    THINKING_ETA_REQUEST_DELAY_SECONDS,
    THINKING_MAX_DURATION_SECONDS,
    THINKING_MAX_ETA_SECONDS,
    THINKING_MIN_ETA_SECONDS,
    THINKING_PREBUFFER_SECONDS,
    TTS_CHUNK_BYTES,
    TTS_PREBUFFER_SECONDS,
    TURN_CONTINUATION_GRACE_SECONDS,
    TURN_MAX_MERGED_PARTS,
    VAD_MAX_UTTERANCE_MS,
)
from server.speech_text import sanitize_for_speech
from server.context_compactor import (
    ActivityGuardResult,
    CompactionSettings,
    CompactionSnapshot,
    IDLE_CHECK_INTERVAL_SECONDS,
    VoiceContextCompactor,
)
from server.runtime_settings import load_runtime_settings, update_runtime_settings
from server.stt import WhisperTranscriber
from server.thinking_sound import iter_thinking_chunks
from server.tts import SpeechSynthesizer
from server.turn_ending import (
    is_conversational_utterance,
    is_incomplete_utterance,
    merge_utterance_parts,
    parse_eta_seconds,
)
from server.usage_tracker import AntigravityQuotaProbe
from server.vad import VoiceActivityDetector

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.session")
MAX_TRANSCRIPT_HISTORY: Final[int] = 40
PACING_MAX_SLEEP_STEP_SECONDS: Final[float] = 0.05
INPUT_MODE_ALWAYS_LISTENING: Final[str] = "always_listening"
INPUT_MODE_PUSH_TO_TALK: Final[str] = "push_to_talk"
PTT_MIN_AUDIO_BYTES: Final[int] = INPUT_FRAME_BYTES * 5
PTT_MAX_AUDIO_BYTES: Final[int] = INPUT_FRAME_BYTES * max(1, VAD_MAX_UTTERANCE_MS // INPUT_FRAME_MS)


@asynccontextmanager
async def _close_async_iter(iterator: AsyncIterator[bytes]) -> AsyncIterator[AsyncIterator[bytes]]:
    """Ensure async chunk generators close promptly on cancellation to stop TTS workers."""
    try:
        yield iterator
    finally:
        close_fn = getattr(iterator, "aclose", None)
        if close_fn is not None:
            await close_fn()


class AudioChunkPacer:
    """Paces outbound PCM16 chunks against wall-clock time so client queues never overflow."""

    def __init__(
        self,
        sample_rate: int,
        prebuffer_seconds: float = TTS_PREBUFFER_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._bytes_per_second = float(max(1, sample_rate) * INPUT_SAMPLE_WIDTH)
        self._prebuffer_seconds = max(0.0, prebuffer_seconds)
        self._clock = clock or (lambda: asyncio.get_running_loop().time())
        self._started_at: float | None = None
        self._audio_seconds: float = 0.0

    def record_chunk(self, num_bytes: int) -> None:
        """Record one transmitted PCM16 chunk, rebasing timeline if playback drained."""
        now = self._clock()
        if self._started_at is None:
            self._started_at = now
        elif (now - self._started_at) > self._audio_seconds:
            # Client already finished earlier audio; rebase to prevent burst catch-up.
            self._started_at = now
            self._audio_seconds = 0.0
        self._audio_seconds += max(0, num_bytes) / self._bytes_per_second

    def pending_sleep_seconds(self) -> float:
        """Return seconds to wait so sent audio stays within the pre-buffer lead."""
        if self._started_at is None:
            return 0.0
        elapsed = self._clock() - self._started_at
        lead = self._audio_seconds - elapsed
        return max(0.0, lead - self._prebuffer_seconds)

    async def pace_after_chunk(self, num_bytes: int) -> None:
        """Record a sent chunk and sleep in short cancellable steps if ahead of pre-buffer."""
        self.record_chunk(num_bytes)
        await self._sleep_until(self._audio_seconds - self._prebuffer_seconds)

    async def wait_for_drain(self) -> None:
        """Wait in short cancellable steps until buffered audio finishes playing on client."""
        if self._started_at is None:
            return
        await self._sleep_until(self._audio_seconds)

    async def _sleep_until(self, target_elapsed: float) -> None:
        """Sleep incrementally until elapsed stream time reaches target_elapsed."""
        if self._started_at is None or target_elapsed <= 0.0:
            return
        while True:
            remaining = target_elapsed - (self._clock() - self._started_at)
            if remaining <= 0.0:
                return
            await asyncio.sleep(min(PACING_MAX_SLEEP_STEP_SECONDS, remaining))


class VoiceSessionHub:
    """Tracks the active mobile voice session and coordinates audio I/O."""

    def __init__(
        self,
        stt: WhisperTranscriber,
        tts: SpeechSynthesizer,
        bridge: AntigravityBridge,
        ambient_delay_s: float = THINKING_AMBIENT_DELAY_SECONDS,
        eta_request_delay_s: float = THINKING_ETA_REQUEST_DELAY_SECONDS,
        estimate_wait_s: float = THINKING_ESTIMATE_WAIT_SECONDS,
        max_thinking_s: float = THINKING_MAX_DURATION_SECONDS,
        tts_prebuffer_s: float = TTS_PREBUFFER_SECONDS,
        thinking_prebuffer_s: float = THINKING_PREBUFFER_SECONDS,
        continuation_grace_s: float = TURN_CONTINUATION_GRACE_SECONDS,
        max_merged_parts: int = TURN_MAX_MERGED_PARTS,
        apk_metadata_provider: Callable[[], dict[str, Any]] | None = None,
        settings_path: Path | None = None,
        compactor: VoiceContextCompactor | None = None,
        idle_check_interval_s: float = IDLE_CHECK_INTERVAL_SECONDS,
        quota_probe: AntigravityQuotaProbe | None = None,
    ) -> None:
        self._stt = stt
        self._tts = tts
        self._bridge = bridge
        self._ambient_delay_s = max(0.0, ambient_delay_s)
        self._eta_request_delay_s = max(0.02, float(eta_request_delay_s))
        self._estimate_wait_s = max(0.02, estimate_wait_s)
        self._max_thinking_s = max(0.05, max_thinking_s)
        self._tts_prebuffer_s = max(0.0, tts_prebuffer_s)
        self._thinking_prebuffer_s = max(0.0, thinking_prebuffer_s)
        self._continuation_grace_s = max(0.01, continuation_grace_s)
        self._max_merged_parts = max(1, max_merged_parts)
        self._apk_metadata_provider = apk_metadata_provider
        self._settings_path = settings_path
        self._idle_check_interval_s = max(0.05, float(idle_check_interval_s))
        self._compactor = compactor or self._build_compactor(settings_path)
        self._quota_probe = quota_probe or AntigravityQuotaProbe()
        self._ws: WebSocket | None = None
        self._device_name: str = ""
        self._connected_at: float | None = None
        self._state: str = "idle"
        self._muted: bool = False
        self._input_mode: str = INPUT_MODE_ALWAYS_LISTENING
        self._ptt_active: bool = False
        self._ptt_frames: list[bytes] = []
        self._ptt_buffered_bytes: int = 0
        self._user_speaking: bool = False
        self._ai_speaking: bool = False
        self._ambient_playing: bool = False
        self._awaiting_reply: bool = False
        self._vad = VoiceActivityDetector()
        self._tts_task: asyncio.Task[None] | None = None
        self._thinking_task: asyncio.Task[None] | None = None
        self._continuation_task: asyncio.Task[None] | None = None
        self._compaction_task: asyncio.Task[None] | None = None
        self._pending_parts: list[str] = []
        self._turn_seq: int = 0
        self._audio_seq: int = 0
        self._send_lock = asyncio.Lock()
        self._stt_lock = asyncio.Lock()
        self._history: deque[dict[str, Any]] = deque(maxlen=MAX_TRANSCRIPT_HISTORY)

    def _build_compactor(self, settings_path: Path | None) -> VoiceContextCompactor:
        """Create a VoiceContextCompactor initialized from persisted runtime settings."""
        if settings_path is None:
            return VoiceContextCompactor()
        initial = load_runtime_settings(settings_path).to_compaction_settings()

        def _persist(updated: CompactionSettings) -> None:
            update_runtime_settings(
                settings_path,
                auto_compact_enabled=updated.enabled,
                auto_compact_turn_threshold=updated.turn_threshold,
                auto_compact_idle_minutes=updated.idle_minutes,
                auto_compact_target_ratio=updated.target_ratio,
                auto_compact_recent_turns=updated.recent_turns_to_keep,
            )

        return VoiceContextCompactor(settings=initial, persist_callback=_persist)

    @property
    def is_connected(self) -> bool:
        """True when a paired Android client holds an active WebSocket."""
        return self._ws is not None

    @property
    def _is_audio_playing(self) -> bool:
        """True while assistant TTS or ambient thinking sound is playing."""
        return self._ai_speaking or self._ambient_playing

    def _has_active_thinking(self) -> bool:
        """True while the background ambient thinking and ETA loop is active."""
        return self._thinking_task is not None and not self._thinking_task.done()

    def _has_active_continuation(self) -> bool:
        """True while the mid-thought continuation grace timer is active."""
        return self._continuation_task is not None and not self._continuation_task.done()

    def _check_voice_activity_guard(self) -> ActivityGuardResult:
        """Return busy whenever speech capture, STT, TTS, thinking, or reply wait is active."""
        if (
            self._user_speaking
            or self._ptt_active
            or self._vad.is_active
            or self._state == "user_speaking"
        ):
            return ActivityGuardResult(busy=True, reason="user_speaking")
        if self._pending_parts or self._has_active_continuation():
            return ActivityGuardResult(busy=True, reason="pending_utterance")
        if self._stt_lock.locked():
            return ActivityGuardResult(busy=True, reason="stt_busy")
        if self._is_audio_playing or self._state == "ai_speaking":
            return ActivityGuardResult(busy=True, reason="ai_speaking")
        if self._has_active_thinking() or self._state == "thinking":
            return ActivityGuardResult(busy=True, reason="thinking_loop")
        if self._awaiting_reply:
            return ActivityGuardResult(busy=True, reason="awaiting_reply")
        return ActivityGuardResult(busy=False, reason="idle")

    def check_activity_guard(self, now: float | None = None) -> ActivityGuardResult:
        """Verify neither live voice I/O nor an attached Antigravity project is running."""
        voice_guard = self._check_voice_activity_guard()
        if voice_guard.busy:
            return voice_guard
        detect_fn = getattr(self._bridge, "detect_active_project_work", None)
        if detect_fn is None:
            return voice_guard
        return detect_fn(now=now)

    def _stage_compaction_handoff(self, snapshot: CompactionSnapshot | None) -> None:
        """Forward a newly compacted voice memory snapshot to the bridge for lazy rollover."""
        if snapshot is None or not snapshot.compacted:
            return
        handoff = self._compactor.peek_pending_handoff()
        stage_fn = getattr(self._bridge, "stage_compacted_handoff", None)
        if handoff and stage_fn is not None:
            stage_fn(handoff)

    def evaluate_turn_compaction(self, now: float | None = None) -> CompactionSnapshot | None:
        """Run guarded turn-threshold auto-compaction when eligible."""
        snapshot = self._compactor.maybe_compact_on_turns(
            activity_guard=lambda: self.check_activity_guard(now=now),
            now=now,
        )
        self._stage_compaction_handoff(snapshot)
        return snapshot

    def evaluate_idle_compaction(self, now: float | None = None) -> CompactionSnapshot | None:
        """Run guarded idle-timer auto-compaction when eligible."""
        snapshot = self._compactor.maybe_compact_on_idle(
            activity_guard=lambda: self.check_activity_guard(now=now),
            now=now,
        )
        self._stage_compaction_handoff(snapshot)
        return snapshot

    def trigger_compaction(
        self,
        reason: str = "manual",
        now: float | None = None,
    ) -> CompactionSnapshot:
        """Trigger a guarded compaction pass immediately and stage bridge rollover."""
        snapshot = self._compactor.compact(
            reason=reason,
            activity_guard=lambda: self.check_activity_guard(now=now),
            now=now,
        )
        self._stage_compaction_handoff(snapshot)
        return snapshot

    def start_compaction_monitor(self) -> None:
        """Start the background idle auto-compaction monitor loop."""
        if self._compaction_task is None or self._compaction_task.done():
            self._compaction_task = asyncio.create_task(self._compaction_monitor_loop())

    async def stop_compaction_monitor(self) -> None:
        """Cancel and await the background idle auto-compaction loop."""
        task = self._compaction_task
        self._compaction_task = None
        await self._cancel_task(task)

    async def _compaction_monitor_loop(self) -> None:
        """Periodically evaluate idle auto-compaction without emitting unsolicited audio."""
        while True:
            await asyncio.sleep(self._idle_check_interval_s)
            try:
                self.evaluate_idle_compaction()
            except Exception as exc:
                LOGGER.warning("Idle compaction check failed: %s", exc)

    def attach_conversation(self, conversation_id: str) -> None:
        """Attach the bridge to a conversation and reset voice memory if switching threads."""
        cleaned = conversation_id.strip()
        if not cleaned:
            return
        previous_conv = self._bridge.conversation_id
        self._bridge.attach_conversation(cleaned)
        if previous_conv and previous_conv != cleaned:
            self._compactor.reset_session()

    def get_compaction_state(self) -> dict[str, Any]:
        """Return active voice auto-compaction configuration and live telemetry."""
        return self._compactor.get_state(activity_guard=self.check_activity_guard)

    def _build_usage_payload(self, quota: dict[str, Any]) -> dict[str, Any]:
        """Combine live voice session metrics with the official Antigravity quota snapshot."""
        payload = self._compactor.get_session_usage()
        payload["inputMode"] = self._input_mode
        payload["bridgeMode"] = self._bridge.mode
        payload["conversationId"] = self._bridge.conversation_id
        payload["quota"] = quota
        return payload

    def get_usage_state(self) -> dict[str, Any]:
        """Return live session usage and cached official quota without blocking the loop."""
        return self._build_usage_payload(self._quota_probe.get_cached_snapshot())

    async def refresh_usage_state(self, force: bool = False) -> dict[str, Any]:
        """Return live session usage after refreshing the cached official quota probe."""
        quota = await asyncio.to_thread(self._quota_probe.refresh_sync, force)
        return self._build_usage_payload(quota)

    async def update_compaction_settings(
        self,
        enabled: bool | None = None,
        turn_threshold: int | None = None,
        idle_minutes: float | None = None,
        target_ratio: float | None = None,
        recent_turns_to_keep: int | None = None,
    ) -> dict[str, Any]:
        """Validate, persist, and apply updated voice auto-compaction thresholds."""
        self._compactor.update_settings(
            enabled=enabled,
            turn_threshold=turn_threshold,
            idle_minutes=idle_minutes,
            target_ratio=target_ratio,
            recent_turns_to_keep=recent_turns_to_keep,
        )
        return self.get_compaction_state()

    def get_status(self) -> dict[str, Any]:
        """Return non-sensitive session telemetry for the loopback dashboard."""
        voice_state = self._tts.get_voice_state()
        active_voice = voice_state["active"]
        accel = self._stt.get_acceleration_state()
        ag_models = self._bridge.get_model_settings()
        compaction = self.get_compaction_state()
        return {
            "connected": self.is_connected,
            "deviceName": self._device_name if self.is_connected else None,
            "connectedAt": self._connected_at if self.is_connected else None,
            "state": self._state,
            "muted": self._muted,
            "inputMode": self._input_mode,
            "pttActive": self._ptt_active,
            "conversationId": self._bridge.conversation_id,
            "bridgeMode": self._bridge.mode,
            "whisperDevice": accel["whisperDevice"],
            "gpuEnabled": accel["gpuEnabled"],
            "gpuAvailable": accel["gpuAvailable"],
            "talkModelLabel": ag_models["talkLabel"],
            "codingModelLabel": ag_models["codingLabel"],
            "autoCompactEnabled": compaction["enabled"],
            "sessionTurns": compaction["sessionTurns"],
            "turnsSinceCompaction": compaction["turnsSinceCompaction"],
            "contextFullnessPercent": compaction["contextFullnessPercent"],
            "compactionCount": compaction["compactionCount"],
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

    def get_antigravity_settings(self) -> dict[str, Any]:
        """Return active Antigravity talk/coding model selections and catalogs."""
        return self._bridge.get_model_settings()

    async def update_antigravity_settings(
        self,
        talk_model: str | None = None,
        talk_effort: str | None = None,
        coding_model: str | None = None,
        coding_effort: str | None = None,
    ) -> dict[str, Any]:
        """Persist and apply updated Antigravity talk and project coding models."""
        return self._bridge.update_model_settings(
            talk_model=talk_model,
            talk_effort=talk_effort,
            coding_model=coding_model,
            coding_effort=coding_effort,
        )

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
        """Append a real user or assistant transcript entry to bounded memory."""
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
        self._input_mode = INPUT_MODE_ALWAYS_LISTENING
        self._reset_ptt_buffer()
        self._user_speaking = False
        await self._cancel_continuation(clear_parts=True)
        self._vad.reset()
        await self._set_state("listening")
        ready_payload: dict[str, Any] = {
            "type": "session_ready",
            "inputSampleRate": INPUT_SAMPLE_RATE,
            "ttsSampleRate": self._tts.sample_rate,
            "conversationId": self._bridge.conversation_id,
            "bridgeMode": self._bridge.mode,
        }
        latest_apk = self._resolve_apk_metadata()
        if latest_apk is not None:
            ready_payload["latestApk"] = latest_apk
        await self._send_json(ready_payload)

    def _resolve_apk_metadata(self) -> dict[str, Any] | None:
        """Return compact APK metadata for session_ready when available."""
        if self._apk_metadata_provider is None:
            return None
        meta = self._apk_metadata_provider()
        if not meta.get("available"):
            return None
        return {
            "versionCode": int(meta["versionCode"]),
            "versionName": str(meta["versionName"]),
            "sha256": str(meta["sha256"]),
            "sizeBytes": int(meta["sizeBytes"]),
        }

    async def push_apk_update(self, metadata: dict[str, Any]) -> bool:
        """Notify the connected Android client that a new APK build is ready over LAN."""
        if self._ws is None or not metadata.get("available"):
            return False
        await self._send_json(
            {
                "type": "apk_update",
                "versionCode": int(metadata["versionCode"]),
                "versionName": str(metadata["versionName"]),
                "sha256": str(metadata["sha256"]),
                "sizeBytes": int(metadata["sizeBytes"]),
            }
        )
        return True

    async def detach_websocket(self, ws: WebSocket) -> None:
        """Clean up state and stop active thinking or TTS audio on disconnect."""
        if self._ws is not ws:
            return
        self._reset_ptt_buffer()
        self._user_speaking = False
        await self._cancel_continuation(clear_parts=True)
        await self.cancel_tts()
        self._ws = None
        self._connected_at = None
        self._ai_speaking = False
        self._ambient_playing = False
        self._awaiting_reply = False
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

    async def _send_audio_json(self, payload: dict[str, Any], audio_seq: int) -> bool:
        """Send a TTS control frame only if this stream has not been superseded."""
        ws = self._ws
        if ws is None:
            return False
        async with self._send_lock:
            if audio_seq != self._audio_seq or self._ws is not ws:
                return False
            try:
                await ws.send_text(json.dumps(payload))
                return True
            except Exception:
                return False

    async def _send_audio_bytes(self, data: bytes, audio_seq: int) -> bool:
        """Send raw PCM bytes only if this stream has not been cancelled or replaced."""
        ws = self._ws
        if ws is None:
            return False
        async with self._send_lock:
            if audio_seq != self._audio_seq or self._ws is not ws:
                return False
            try:
                await ws.send_bytes(data)
                return True
            except Exception:
                return False

    async def _send_tts_header(self, sample_rate: int, audio_seq: int) -> bool:
        """Send the tts_start frame informing Android of the outgoing PCM sample rate."""
        return await self._send_audio_json(
            {
                "type": "tts_start",
                "sampleRate": sample_rate,
                "encoding": "pcm_s16le",
                "channels": 1,
            },
            audio_seq,
        )

    async def _send_paced_buffer(
        self,
        data: bytes,
        pacer: AudioChunkPacer,
        audio_seq: int,
    ) -> bool:
        """Send PCM bytes in WebSocket-sized chunks while pacing ahead of real-time."""
        for offset in range(0, len(data), TTS_CHUNK_BYTES):
            piece = data[offset : offset + TTS_CHUNK_BYTES]
            if not await self._send_audio_bytes(piece, audio_seq):
                return False
            await pacer.pace_after_chunk(len(piece))
        return True

    async def _set_state(self, state: str) -> None:
        """Update and broadcast the current voice state to the overlay."""
        self._state = state
        await self._send_json({"type": "state", "state": state})

    def _reset_ptt_buffer(self) -> None:
        """Clear active Push-to-Talk capture state and accumulated PCM frames."""
        self._ptt_active = False
        self._ptt_frames.clear()
        self._ptt_buffered_bytes = 0

    async def _handle_input_mode(self, raw_mode: Any) -> None:
        """Switch between Always-Listening VAD and Push-to-Talk capture cleanly."""
        normalized = str(raw_mode or "").strip().lower()
        next_mode = (
            INPUT_MODE_PUSH_TO_TALK
            if normalized == INPUT_MODE_PUSH_TO_TALK
            else INPUT_MODE_ALWAYS_LISTENING
        )
        was_ptt = self._ptt_active
        self._input_mode = next_mode
        self._reset_ptt_buffer()
        self._vad.reset()
        if was_ptt:
            self._user_speaking = False
            await self._handle_empty_transcript()

    async def _handle_ptt_start(self) -> None:
        """Begin Push-to-Talk capture, interrupting active playback when needed."""
        if self._muted:
            return
        self._reset_ptt_buffer()
        self._ptt_active = True
        self._user_speaking = True
        self._compactor.touch_activity()
        await self._cancel_continuation(clear_parts=False)
        self._vad.reset()
        if self._is_audio_playing or self._has_active_thinking():
            await self.cancel_tts()
        await self._set_state("user_speaking")

    async def _handle_ptt_end(self) -> None:
        """Finish Push-to-Talk capture and transcribe buffered PCM immediately."""
        if not self._ptt_active:
            return
        audio = b"".join(self._ptt_frames)
        self._reset_ptt_buffer()
        self._user_speaking = False
        self._compactor.touch_activity()
        self._vad.reset()
        if len(audio) >= PTT_MIN_AUDIO_BYTES:
            asyncio.create_task(self._process_utterance(audio, force_dispatch=True))
            return
        await self._handle_empty_transcript()

    async def _handle_ptt_cancel(self) -> None:
        """Abort Push-to-Talk capture without transcribing (e.g., drag or double-tap)."""
        if not self._ptt_active:
            return
        self._reset_ptt_buffer()
        self._user_speaking = False
        self._vad.reset()
        await self._handle_empty_transcript()

    async def _handle_ptt_audio_frame(self, pcm_bytes: bytes) -> None:
        """Buffer incoming PCM frames during active Push-to-Talk up to the max duration."""
        self._ptt_frames.append(pcm_bytes)
        self._ptt_buffered_bytes += len(pcm_bytes)
        if self._ptt_buffered_bytes >= PTT_MAX_AUDIO_BYTES:
            await self._handle_ptt_end()

    async def handle_control(self, message: dict[str, Any]) -> None:
        """Process an incoming JSON control message from the Android app."""
        kind = str(message.get("type") or "")
        if kind == "ping":
            await self._send_json({"type": "pong", "ts": time.time()})
            return
        if kind == "input_mode":
            await self._handle_input_mode(message.get("mode"))
            return
        if kind == "ptt_start":
            await self._handle_ptt_start()
            return
        if kind == "ptt_end":
            await self._handle_ptt_end()
            return
        if kind == "ptt_cancel":
            await self._handle_ptt_cancel()
            return
        if kind == "mute":
            self._muted = bool(message.get("muted", False))
            self._reset_ptt_buffer()
            self._user_speaking = False
            self._awaiting_reply = False
            self._compactor.touch_activity()
            await self._cancel_continuation(clear_parts=True)
            self._vad.reset()
            if self._muted:
                await self.cancel_tts()
            await self._set_state("muted" if self._muted else "listening")
            return
        if kind == "barge_in":
            self._reset_ptt_buffer()
            self._user_speaking = False
            self._awaiting_reply = False
            self._compactor.touch_activity()
            await self._cancel_continuation(clear_parts=False)
            self._vad.reset()
            await self.cancel_tts()
            await self._set_state("muted" if self._muted else "listening")
            return
        if kind == "end_utterance":
            self._compactor.touch_activity()
            if self._ptt_active:
                await self._handle_ptt_end()
                return
            audio = self._vad.force_flush()
            self._user_speaking = False
            if audio:
                asyncio.create_task(self._process_utterance(audio, force_dispatch=True))
                return
            if self._pending_parts:
                await self._cancel_continuation(clear_parts=False)
                await self._flush_pending_utterance()
            return
        if kind == "attach":
            self.attach_conversation(str(message.get("conversationId") or ""))
            return
        if kind == "set_gpu":
            state = await self.set_gpu_enabled(bool(message.get("enabled", True)))
            await self._send_json({"type": "settings_updated", **state})

    async def handle_audio_frame(self, pcm_bytes: bytes) -> None:
        """Route incoming 16 kHz PCM16 audio to PTT capture or always-on VAD."""
        if self._muted or not pcm_bytes:
            return
        if self._ptt_active:
            await self._handle_ptt_audio_frame(pcm_bytes)
            return
        if self._input_mode == INPUT_MODE_PUSH_TO_TALK:
            # Drop stray audio when Push-to-Talk is idle so ambient room noise never triggers turns.
            return
        # Apply elevated barge-in gating only during spoken TTS, not soft ambient pulses.
        event = self._vad.process_frame(pcm_bytes, ai_speaking=self._ai_speaking)
        if event.kind == "speech_start":
            self._user_speaking = True
            self._compactor.touch_activity()
            await self._cancel_continuation(clear_parts=False)
            if event.barge_in or self._is_audio_playing or self._has_active_thinking():
                await self.cancel_tts()
            await self._set_state("user_speaking")
            return
        if event.kind == "speech_cancelled":
            self._user_speaking = False
            await self._handle_empty_transcript()
            return
        if event.kind == "utterance" and event.audio_bytes:
            self._user_speaking = False
            asyncio.create_task(self._process_utterance(event.audio_bytes))

    async def _cancel_continuation(self, clear_parts: bool = False) -> None:
        """Cancel any pending mid-thought hold timer and optionally clear buffered parts."""
        task = self._continuation_task
        self._continuation_task = None
        await self._cancel_task(task)
        if clear_parts:
            self._pending_parts.clear()

    def _schedule_continuation_flush(self) -> None:
        """Start a short grace timer before dispatching an incomplete utterance."""
        old_task = self._continuation_task
        if old_task is not None and not old_task.done():
            old_task.cancel()
        self._continuation_task = asyncio.create_task(self._run_continuation_timer())

    async def _run_continuation_timer(self) -> None:
        """Wait for continuation speech, then flush buffered fragments if user stays silent."""
        try:
            await asyncio.sleep(self._continuation_grace_s)
        except asyncio.CancelledError:
            raise
        if self._user_speaking or self._muted or not self._pending_parts:
            return
        await self._flush_pending_utterance()

    async def _flush_pending_utterance(self) -> None:
        """Merge buffered speech fragments and dispatch them as one user turn."""
        if not self._pending_parts:
            return
        combined = merge_utterance_parts(self._pending_parts)
        self._pending_parts.clear()
        if not combined:
            return
        self._record_turn("user", combined)
        self._compactor.record_turn("user", combined)
        await self._send_json({"type": "transcript", "role": "user", "text": combined})
        await self._set_state("thinking")
        await self._dispatch_transcript(combined)

    async def _process_utterance(self, pcm_bytes: bytes, force_dispatch: bool = False) -> None:
        """Transcribe spoken audio, hold mid-thought trail-offs, and dispatch finished turns."""
        async with self._stt_lock:
            if not self._user_speaking:
                await self.cancel_tts()
                await self._set_state("thinking")
            try:
                transcript = await asyncio.to_thread(self._stt.transcribe_pcm16, pcm_bytes)
            except Exception as exc:
                LOGGER.warning("Transcription failed: %s", exc)
                await self._send_json({"type": "error", "message": "transcription_failed"})
                await self._set_state("muted" if self._muted else "listening")
                return
            if not transcript:
                await self._handle_empty_transcript()
                return
            self._pending_parts.append(transcript)
            if self._should_hold_for_merge(force_dispatch):
                await self._cancel_continuation(clear_parts=False)
                await self._set_state("user_speaking")
                return
            combined = merge_utterance_parts(self._pending_parts)
            if self._should_wait_for_continuation(combined, force_dispatch):
                self._schedule_continuation_flush()
                await self._set_state("listening")
                return
            await self._flush_pending_utterance()

    async def _handle_empty_transcript(self) -> None:
        """Resume continuation wait or restore listening state after a silent STT result."""
        if self._pending_parts and not self._user_speaking:
            self._schedule_continuation_flush()
            await self._set_state("listening")
            return
        if self.is_connected and not self._user_speaking:
            await self._set_state("muted" if self._muted else "listening")

    def _should_hold_for_merge(self, force_dispatch: bool) -> bool:
        """True when the user started speaking again while STT was still transcribing."""
        return (
            self._user_speaking
            and not force_dispatch
            and len(self._pending_parts) < self._max_merged_parts
        )

    def _should_wait_for_continuation(self, combined: str, force_dispatch: bool) -> bool:
        """True when the merged transcript trails off and more parts are still allowed."""
        return (
            not force_dispatch
            and len(self._pending_parts) < self._max_merged_parts
            and is_incomplete_utterance(combined)
        )

    async def _dispatch_transcript(self, transcript: str) -> None:
        """Start thinking feedback when bridged and deliver the user turn to Antigravity."""
        turn_id: int | None = None
        if self._bridge.mode == "agentapi" and self.is_connected and not self._muted:
            ambient_only = is_conversational_utterance(transcript)
            turn_id = self._start_thinking_loop(ambient_only=ambient_only)
        had_pending_handoff = self._compactor.peek_pending_handoff() is not None
        result = await self._bridge.send_user_utterance(transcript)
        self._sync_rollover_after_send(result, had_pending_handoff)
        status = result.get("status")
        if status == "sent":
            self._awaiting_reply = True
            return
        if status == "standalone":
            self._awaiting_reply = False
            await self.speak_text(f"I heard: {transcript}")
            return
        if status == "error":
            self._awaiting_reply = False
            await self._handle_bridge_error(turn_id, result.get("message", "bridge_error"))

    def _sync_rollover_after_send(
        self,
        result: dict[str, str],
        had_pending_handoff: bool,
    ) -> None:
        """Synchronize compactor rollover status with the bridge send outcome."""
        if result.get("compactedRollover") == "true":
            self._compactor.mark_rollover_applied()
            return
        bridge_still_pending = bool(getattr(self._bridge, "has_pending_handoff", False))
        if had_pending_handoff and not bridge_still_pending:
            self._compactor.clear_pending_handoff()

    async def _handle_bridge_error(self, turn_id: int | None, message: str) -> None:
        """Stop thinking feedback and report bridge errors unless another turn already took over."""
        if turn_id is not None and self._turn_seq != turn_id:
            LOGGER.warning("Ignoring bridge error for superseded turn: %s", message)
            return
        await self.cancel_tts()
        await self._send_json({"type": "error", "message": message})
        if self.is_connected:
            await self._set_state("muted" if self._muted else "listening")

    async def _cancel_task(self, task: asyncio.Task[None] | None) -> None:
        """Cancel a running asyncio task and wait for its cleanup."""
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def cancel_tts(self) -> None:
        """Interrupt active TTS or ambient thinking audio and notify the phone."""
        self._turn_seq += 1
        self._audio_seq += 1
        was_playing = self._is_audio_playing
        thinking_task = self._thinking_task
        tts_task = self._tts_task
        self._thinking_task = None
        self._tts_task = None
        self._ai_speaking = False
        self._ambient_playing = False
        if thinking_task is not None and not thinking_task.done():
            thinking_task.cancel()
        if tts_task is not None and not tts_task.done():
            tts_task.cancel()
        if was_playing:
            # Emit tts_cancel immediately; bumped _audio_seq blocks any stale chunks.
            await self._send_json({"type": "tts_cancel"})
        await self._cancel_task(thinking_task)
        await self._cancel_task(tts_task)

    def _start_thinking_loop(
        self,
        ambient_only: bool = False,
        custom_wait_s: float | None = None,
    ) -> int:
        """Launch the background ambient thinking and silent ETA prompt task."""
        self._turn_seq += 1
        turn_id = self._turn_seq
        self._thinking_task = asyncio.create_task(
            self._run_thinking_loop(
                turn_id,
                ambient_only=ambient_only,
                custom_wait_s=custom_wait_s,
            )
        )
        return turn_id

    def _remaining_thinking_s(self, started_at: float) -> float:
        """Return remaining seconds allowed for this thinking turn."""
        return max(0.0, self._max_thinking_s - (time.monotonic() - started_at))

    def _can_continue_thinking(self, turn_id: int, started_at: float) -> bool:
        """Return True while this thinking turn remains active and within its max timeout."""
        if self._turn_seq != turn_id or not self.is_connected or self._muted:
            return False
        return (time.monotonic() - started_at) < self._max_thinking_s

    async def _request_bridge_eta(self, turn_id: int) -> None:
        """Ask the active Antigravity bridge for an ETA without blocking or crashing."""
        request_fn = getattr(self._bridge, "request_time_estimate", None)
        if request_fn is None or self._turn_seq != turn_id:
            return
        try:
            await request_fn()
        except Exception as exc:
            LOGGER.warning("Failed to request ETA from bridge: %s", exc)

    async def _sleep_ambient_lead_in(self, max_wait_s: float) -> float:
        """Pause briefly in silence before ambient pulses so fast replies start cleanly."""
        lead_silence = min(self._ambient_delay_s, max_wait_s)
        if lead_silence <= 0.0:
            return 0.0
        await asyncio.sleep(lead_silence)
        return lead_silence

    async def _stream_ambient_until_done(self, turn_id: int, started_at: float) -> None:
        """Stream subtle ambient thinking pulses until cancelled or max thinking elapses."""
        while self._can_continue_thinking(turn_id, started_at):
            quiet_window = min(self._estimate_wait_s, self._remaining_thinking_s(started_at))
            if quiet_window <= 0.0:
                return
            await self._stream_thinking_sound(quiet_window)

    async def _run_ambient_only_loop(self, turn_id: int, started_at: float) -> None:
        """Stream only gentle ambient thinking pulses without requesting an agent ETA."""
        await self._sleep_ambient_lead_in(self._remaining_thinking_s(started_at))
        if not self._can_continue_thinking(turn_id, started_at):
            return
        await self._stream_ambient_until_done(turn_id, started_at)

    async def _run_eta_wait_loop(
        self,
        turn_id: int,
        started_at: float,
        wait_s: float,
        include_lead_silence: bool = False,
    ) -> None:
        """Stream ambient pulses until wait_s elapses, then silently prompt the agent for an ETA."""
        wait_budget = min(wait_s, self._remaining_thinking_s(started_at))
        lead_waited = await self._sleep_ambient_lead_in(wait_budget) if include_lead_silence else 0.0
        if not self._can_continue_thinking(turn_id, started_at):
            return
        ambient_window = max(0.0, wait_budget - lead_waited)
        await self._stream_thinking_sound(ambient_window)
        if not self._can_continue_thinking(turn_id, started_at):
            return
        await self._request_bridge_eta(turn_id)
        await self._stream_ambient_until_done(turn_id, started_at)

    async def _run_thinking_loop(
        self,
        turn_id: int,
        ambient_only: bool = False,
        custom_wait_s: float | None = None,
    ) -> None:
        """Coordinate ambient-only or silent ETA-request thinking feedback without canned speech."""
        started_at = time.monotonic()
        try:
            if ambient_only:
                await self._run_ambient_only_loop(turn_id, started_at)
            elif custom_wait_s is not None:
                await self._run_eta_wait_loop(turn_id, started_at, custom_wait_s)
            else:
                await self._run_eta_wait_loop(
                    turn_id,
                    started_at,
                    self._eta_request_delay_s,
                    include_lead_silence=True,
                )
        except asyncio.CancelledError:
            raise
        finally:
            if self._turn_seq == turn_id and self.is_connected and self._state == "thinking":
                next_state = "muted" if self._muted else "listening"
                await self._set_state(next_state)

    async def _stream_thinking_sound(self, duration_seconds: float) -> None:
        """Stream subtle Hann-enveloped ambient pulses gently during wait intervals."""
        if duration_seconds <= 0.0 or not self.is_connected or self._muted:
            return
        audio_seq = self._audio_seq
        sample_rate = self._tts.sample_rate
        pacer = AudioChunkPacer(sample_rate, prebuffer_seconds=self._thinking_prebuffer_s)
        self._ambient_playing = True
        try:
            if not await self._send_tts_header(sample_rate, audio_seq):
                return
            for chunk in iter_thinking_chunks(sample_rate, duration_seconds=duration_seconds):
                if not await self._send_audio_bytes(chunk, audio_seq):
                    return
                await pacer.pace_after_chunk(len(chunk))
            await self._send_audio_json({"type": "tts_end"}, audio_seq)
            await pacer.wait_for_drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Thinking sound streaming failed: %s", exc)
        finally:
            if self._audio_seq == audio_seq:
                self._ambient_playing = False

    def _resolve_custom_wait(
        self,
        spoken: str,
        resume_thinking: bool,
        next_checkin_s: float | None,
    ) -> float | None:
        """Resolve an explicit or parsed ETA check-in delay for continuing thinking."""
        if not resume_thinking:
            return None
        if next_checkin_s is not None:
            return max(0.02, min(THINKING_MAX_ETA_SECONDS, float(next_checkin_s)))
        parsed = parse_eta_seconds(
            spoken,
            min_seconds=THINKING_MIN_ETA_SECONDS,
            max_seconds=THINKING_MAX_ETA_SECONDS,
        )
        return parsed if parsed is not None else self._estimate_wait_s

    async def speak_text(
        self,
        text: str,
        resume_thinking: bool = False,
        next_checkin_s: float | None = None,
    ) -> None:
        """Sanitize text, cancel active audio, record turn, and stream TTS."""
        spoken = sanitize_for_speech(text)
        if not spoken:
            return
        if self._user_speaking or self._pending_parts:
            LOGGER.debug("Suppressing reply while user is actively speaking or mid-thought")
            return
        self._record_turn("assistant", spoken)
        if resume_thinking:
            self._compactor.touch_activity()
        else:
            self._awaiting_reply = False
            self._compactor.record_turn("assistant", spoken)
        await self.cancel_tts()
        if not self.is_connected:
            LOGGER.debug("No phone connected; queued reply skipped")
            if not resume_thinking:
                self.evaluate_turn_compaction()
            return
        resolved_wait = self._resolve_custom_wait(spoken, resume_thinking, next_checkin_s)
        await self._send_json({"type": "transcript", "role": "assistant", "text": spoken})
        self._tts_task = asyncio.create_task(
            self._stream_tts(
                spoken,
                resume_thinking=resume_thinking,
                custom_wait_s=resolved_wait,
            )
        )

    async def _stream_tts(
        self,
        spoken: str,
        resume_thinking: bool = False,
        custom_wait_s: float | None = None,
    ) -> None:
        """Synthesize and stream paced PCM chunks over the active WebSocket."""
        audio_seq = self._audio_seq
        self._ai_speaking = True
        await self._set_state("thinking" if resume_thinking else "ai_speaking")
        cancelled = False
        try:
            sample_rate, chunks = await self._tts.synthesize_pcm_stream(spoken)
            pacer = AudioChunkPacer(sample_rate, prebuffer_seconds=self._tts_prebuffer_s)
            if not await self._send_tts_header(sample_rate, audio_seq):
                cancelled = True
                return
            async with _close_async_iter(chunks):
                async for chunk in chunks:
                    if not await self._send_paced_buffer(chunk, pacer, audio_seq):
                        cancelled = True
                        return
            await self._send_audio_json({"type": "tts_end"}, audio_seq)
            await pacer.wait_for_drain()
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            LOGGER.warning("TTS streaming failed: %s", exc)
            await self._send_json({"type": "error", "message": "tts_failed"})
        finally:
            if self._audio_seq == audio_seq:
                self._ai_speaking = False
            is_active = not cancelled and self._audio_seq == audio_seq and self.is_connected
            if is_active and not self._muted:
                await self._finish_active_tts_turn(resume_thinking, custom_wait_s)
            elif is_active and self._muted:
                await self._set_state("muted")
                if not resume_thinking:
                    self.evaluate_turn_compaction()

    async def _finish_active_tts_turn(
        self,
        resume_thinking: bool,
        custom_wait_s: float | None,
    ) -> None:
        """Transition state after unmuted TTS ends and evaluate turn compaction if done."""
        if resume_thinking:
            await self._set_state("thinking")
            self._start_thinking_loop(custom_wait_s=custom_wait_s)
            return
        await self._set_state("listening")
        self.evaluate_turn_compaction()
