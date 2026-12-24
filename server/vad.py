"""Energy-based voice activity detector with pre-roll and barge-in detection."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Final

import numpy as np

from server.config import (
    INPUT_FRAME_MS,
    VAD_BARGE_IN_MULTIPLIER,
    VAD_BASE_ENERGY_THRESHOLD,
    VAD_END_SILENCE_MS,
    VAD_MAX_UTTERANCE_MS,
    VAD_MIN_SPEECH_MS,
    VAD_PRE_ROLL_FRAMES,
)

NOISE_ADAPT_ALPHA: Final[float] = 0.04
NOISE_FLOOR_MULTIPLIER: Final[float] = 2.6
MAX_NOISE_FLOOR: Final[float] = 0.05


def compute_pcm16_rms(frame_bytes: bytes) -> float:
    """Compute normalized RMS amplitude (0.0 to 1.0) for 16-bit mono PCM bytes."""
    if not frame_bytes:
        return 0.0
    samples = np.frombuffer(frame_bytes, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return 0.0
    mean_square = float(np.mean(samples * samples))
    return min(1.0, math.sqrt(mean_square) / 32768.0)


@dataclass
class VadEvent:
    """Output emitted after processing one audio frame."""

    kind: str  # "none", "speech_start", "utterance"
    rms: float
    audio_bytes: bytes = b""
    barge_in: bool = False


class VoiceActivityDetector:
    """Segments continuous PCM frames into discrete spoken utterances."""

    def __init__(
        self,
        frame_ms: int = INPUT_FRAME_MS,
        base_threshold: float = VAD_BASE_ENERGY_THRESHOLD,
        min_speech_ms: int = VAD_MIN_SPEECH_MS,
        end_silence_ms: int = VAD_END_SILENCE_MS,
        max_utterance_ms: int = VAD_MAX_UTTERANCE_MS,
    ) -> None:
        self._frame_ms = frame_ms
        self._base_threshold = base_threshold
        self._min_speech_frames = max(1, min_speech_ms // frame_ms)
        self._end_silence_frames = max(1, end_silence_ms // frame_ms)
        self._max_utterance_frames = max(1, max_utterance_ms // frame_ms)
        self._noise_floor = base_threshold * 0.35
        self._pre_roll: deque[bytes] = deque(maxlen=VAD_PRE_ROLL_FRAMES)
        self._active_frames: list[bytes] = []
        self._speaking = False
        self._speech_frames = 0
        self._silence_frames = 0

    def _current_threshold(self, ai_speaking: bool) -> float:
        """Compute adaptive speech threshold, raised slightly during AI playback."""
        adaptive = min(MAX_NOISE_FLOOR, self._noise_floor) * NOISE_FLOOR_MULTIPLIER
        threshold = max(self._base_threshold, adaptive)
        if ai_speaking:
            return threshold * VAD_BARGE_IN_MULTIPLIER
        return threshold

    def _update_noise_floor(self, rms: float) -> None:
        """Slowly track ambient room noise while idle."""
        delta = rms - self._noise_floor
        self._noise_floor = max(0.002, self._noise_floor + NOISE_ADAPT_ALPHA * delta)

    def _finalize_utterance(self) -> VadEvent:
        """Flush buffered audio and reset state after an utterance completes."""
        audio = b"".join(self._active_frames)
        had_enough_speech = self._speech_frames >= self._min_speech_frames
        self._active_frames.clear()
        self._speaking = False
        self._speech_frames = 0
        self._silence_frames = 0
        if not had_enough_speech:
            return VadEvent(kind="none", rms=0.0)
        return VadEvent(kind="utterance", rms=0.0, audio_bytes=audio)

    def force_flush(self) -> bytes | None:
        """Return currently buffered speech bytes immediately if enough speech exists."""
        if not self._speaking or self._speech_frames < self._min_speech_frames:
            self.reset()
            return None
        audio = b"".join(self._active_frames)
        self.reset()
        return audio

    def reset(self) -> None:
        """Clear all active utterance buffers without altering the noise floor."""
        self._active_frames.clear()
        self._pre_roll.clear()
        self._speaking = False
        self._speech_frames = 0
        self._silence_frames = 0

    def process_frame(self, frame_bytes: bytes, ai_speaking: bool = False) -> VadEvent:
        """Feed one 20 ms PCM16 frame and return any resulting VAD event."""
        rms = compute_pcm16_rms(frame_bytes)
        threshold = self._current_threshold(ai_speaking)
        is_speech = rms >= threshold

        if not self._speaking:
            return self._handle_idle_frame(frame_bytes, rms, is_speech, ai_speaking)
        return self._handle_active_frame(frame_bytes, rms, is_speech)

    def _handle_idle_frame(
        self,
        frame_bytes: bytes,
        rms: float,
        is_speech: bool,
        ai_speaking: bool,
    ) -> VadEvent:
        """Handle a frame while waiting for speech to begin."""
        self._pre_roll.append(frame_bytes)
        if not is_speech:
            self._update_noise_floor(rms)
            return VadEvent(kind="none", rms=rms)
        self._speaking = True
        self._speech_frames = 1
        self._silence_frames = 0
        self._active_frames = list(self._pre_roll)
        self._pre_roll.clear()
        return VadEvent(kind="speech_start", rms=rms, barge_in=ai_speaking)

    def _handle_active_frame(
        self,
        frame_bytes: bytes,
        rms: float,
        is_speech: bool,
    ) -> VadEvent:
        """Handle a frame while capturing an active utterance."""
        self._active_frames.append(frame_bytes)
        if is_speech:
            self._speech_frames += 1
            self._silence_frames = 0
        else:
            self._silence_frames += 1
        reached_silence = self._silence_frames >= self._end_silence_frames
        reached_limit = len(self._active_frames) >= self._max_utterance_frames
        if reached_silence or reached_limit:
            event = self._finalize_utterance()
            event.rms = rms
            return event
        return VadEvent(kind="none", rms=rms)
