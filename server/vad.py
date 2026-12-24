"""Speech-band high-pass energy VAD with hysteresis, pre-roll, and sustained barge-in."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Final

import numpy as np

from server.config import (
    INPUT_FRAME_MS,
    INPUT_SAMPLE_RATE,
    VAD_BARGE_IN_CONFIRM_MS,
    VAD_BARGE_IN_MULTIPLIER,
    VAD_BASE_ENERGY_THRESHOLD,
    VAD_END_SILENCE_MS,
    VAD_GATE_CLOSE_RATIO,
    VAD_HIGHPASS_CUTOFF_HZ,
    VAD_MAX_BARGE_IN_THRESHOLD,
    VAD_MAX_UTTERANCE_MS,
    VAD_MIN_SPEECH_MS,
    VAD_NOISE_FLOOR_MULTIPLIER,
    VAD_ONSET_MAX_DIP_MS,
    VAD_PRE_ROLL_FRAMES,
    VAD_START_CONFIRM_MS,
)

NOISE_ADAPT_ALPHA: Final[float] = 0.04
INITIAL_NOISE_FLOOR_RATIO: Final[float] = 0.25
MIN_NOISE_FLOOR: Final[float] = 0.002
MAX_NOISE_FLOOR: Final[float] = 0.035
MIN_SPEECH_FRAMES_FOR_DIP_GRACE: Final[int] = 2
PCM16_FULL_SCALE: Final[float] = 32768.0


def _samples_rms(samples: np.ndarray) -> float:
    """Compute normalized RMS amplitude (0.0 to 1.0) from PCM16-scale float32 samples."""
    if samples.size == 0:
        return 0.0
    mean_square = float(np.mean(samples * samples))
    return min(1.0, math.sqrt(mean_square) / PCM16_FULL_SCALE)


def compute_pcm16_rms(frame_bytes: bytes) -> float:
    """Compute normalized RMS amplitude (0.0 to 1.0) for 16-bit mono PCM bytes."""
    if not frame_bytes:
        return 0.0
    samples = np.frombuffer(frame_bytes, dtype=np.int16).astype(np.float32)
    return _samples_rms(samples)


def _compute_highpass_alpha(cutoff_hz: float, sample_rate: int) -> float:
    """Compute the 1st-order RC high-pass filter coefficient alpha."""
    if cutoff_hz <= 0.0 or sample_rate <= 0:
        return 1.0
    rc_term = 2.0 * math.pi * cutoff_hz / float(sample_rate)
    return 1.0 / (1.0 + rc_term)


class HighPassFilter:
    """Lightweight 1st-order high-pass filter removing low-frequency rumble before gating."""

    def __init__(
        self,
        cutoff_hz: float = VAD_HIGHPASS_CUTOFF_HZ,
        sample_rate: int = INPUT_SAMPLE_RATE,
    ) -> None:
        self._cutoff_hz = max(0.0, cutoff_hz)
        self._alpha = _compute_highpass_alpha(self._cutoff_hz, sample_rate)
        self._prev_x: float = 0.0
        self._prev_y: float = 0.0

    def reset(self) -> None:
        """Clear filter state when starting a new audio stream."""
        self._prev_x = 0.0
        self._prev_y = 0.0

    def process_rms(self, frame_bytes: bytes) -> float:
        """Filter one mono PCM16 frame and return its normalized speech-band RMS."""
        if not frame_bytes:
            return 0.0
        samples = np.frombuffer(frame_bytes, dtype=np.int16).astype(np.float32)
        if samples.size == 0:
            return 0.0
        if self._cutoff_hz <= 0.0:
            return _samples_rms(samples)
        return _samples_rms(self._filter_samples(samples))

    def _filter_samples(self, samples: np.ndarray) -> np.ndarray:
        """Apply y[n] = alpha * (y[n-1] + x[n] - x[n-1]) continuously across frames."""
        alpha = self._alpha
        prev_x = self._prev_x
        prev_y = self._prev_y
        out = np.empty(samples.size, dtype=np.float32)
        for idx, sample in enumerate(samples.tolist()):
            prev_y = alpha * (prev_y + sample - prev_x)
            prev_x = sample
            out[idx] = prev_y
        self._prev_x = prev_x
        self._prev_y = prev_y
        return out


@dataclass
class VadEvent:
    """Output emitted after processing one audio frame."""

    kind: str  # "none", "speech_start", "speech_cancelled", "utterance"
    rms: float
    audio_bytes: bytes = b""
    barge_in: bool = False


class VoiceActivityDetector:
    """Segments continuous PCM frames into utterances with noise gating and anti-interruption."""

    def __init__(
        self,
        frame_ms: int = INPUT_FRAME_MS,
        sample_rate: int = INPUT_SAMPLE_RATE,
        base_threshold: float = VAD_BASE_ENERGY_THRESHOLD,
        min_speech_ms: int = VAD_MIN_SPEECH_MS,
        end_silence_ms: int = VAD_END_SILENCE_MS,
        max_utterance_ms: int = VAD_MAX_UTTERANCE_MS,
        start_confirm_ms: int = VAD_START_CONFIRM_MS,
        barge_in_confirm_ms: int = VAD_BARGE_IN_CONFIRM_MS,
        barge_in_multiplier: float = VAD_BARGE_IN_MULTIPLIER,
        max_barge_in_threshold: float = VAD_MAX_BARGE_IN_THRESHOLD,
        onset_max_dip_ms: int = VAD_ONSET_MAX_DIP_MS,
        noise_floor_multiplier: float = VAD_NOISE_FLOOR_MULTIPLIER,
        gate_close_ratio: float = VAD_GATE_CLOSE_RATIO,
        highpass_cutoff_hz: float = VAD_HIGHPASS_CUTOFF_HZ,
    ) -> None:
        self._frame_ms = frame_ms
        self._base_threshold = base_threshold
        self._barge_in_multiplier = barge_in_multiplier
        self._max_barge_in_threshold = max_barge_in_threshold
        self._noise_floor_multiplier = noise_floor_multiplier
        self._gate_close_ratio = max(0.1, min(1.0, gate_close_ratio))
        self._start_confirm_frames = max(1, math.ceil(start_confirm_ms / frame_ms))
        self._barge_in_confirm_frames = max(1, math.ceil(barge_in_confirm_ms / frame_ms))
        self._onset_max_dip_frames = max(0, onset_max_dip_ms // frame_ms)
        self._min_speech_frames = max(1, min_speech_ms // frame_ms)
        self._end_silence_frames = max(1, end_silence_ms // frame_ms)
        self._max_utterance_frames = max(1, max_utterance_ms // frame_ms)
        self._highpass = HighPassFilter(cutoff_hz=highpass_cutoff_hz, sample_rate=sample_rate)
        self._noise_floor = min(MAX_NOISE_FLOOR, base_threshold * INITIAL_NOISE_FLOOR_RATIO)
        self._pre_roll: deque[bytes] = deque(maxlen=VAD_PRE_ROLL_FRAMES)
        self._staged_frames: list[bytes] = []
        self._staged_speech_frames = 0
        self._staged_dip_frames = 0
        self._active_frames: list[bytes] = []
        self._speaking = False
        self._gate_open = False
        self._speech_frames = 0
        self._silence_frames = 0

    @property
    def is_active(self) -> bool:
        """True while speech is actively buffered or confirming onset."""
        return self._speaking or bool(self._staged_frames)

    def _current_threshold(self, ai_speaking: bool) -> float:
        """Compute adaptive speech-open threshold with bounded echo margin during AI speech."""
        adaptive = min(MAX_NOISE_FLOOR, self._noise_floor) * self._noise_floor_multiplier
        normal_threshold = max(self._base_threshold, adaptive)
        if not ai_speaking:
            return normal_threshold
        # Add bounded echo margin so moderate room noise cannot lock out barge-in.
        echo_margin = self._base_threshold * max(0.0, self._barge_in_multiplier - 1.0)
        cap = max(
            normal_threshold,
            self._max_barge_in_threshold,
            self._base_threshold * self._barge_in_multiplier,
        )
        return min(cap, normal_threshold + echo_margin)

    def _evaluate_gate(self, rms: float, open_threshold: float) -> bool:
        """Apply noise-gate hysteresis so active speech tolerates brief syllable dips."""
        close_threshold = open_threshold * self._gate_close_ratio
        active_threshold = close_threshold if self._gate_open else open_threshold
        self._gate_open = rms >= active_threshold
        return self._gate_open

    def _update_noise_floor(self, rms: float) -> None:
        """Slowly track ambient room noise while idle and silent."""
        delta = rms - self._noise_floor
        updated = self._noise_floor + NOISE_ADAPT_ALPHA * delta
        self._noise_floor = max(MIN_NOISE_FLOOR, min(MAX_NOISE_FLOOR, updated))

    def _finalize_utterance(self) -> VadEvent:
        """Flush buffered raw audio and reset utterance state after trailing silence."""
        audio = b"".join(self._active_frames)
        had_enough_speech = self._speech_frames >= self._min_speech_frames
        self._active_frames.clear()
        self._staged_frames.clear()
        self._staged_speech_frames = 0
        self._staged_dip_frames = 0
        self._speaking = False
        self._gate_open = False
        self._speech_frames = 0
        self._silence_frames = 0
        if not had_enough_speech:
            return VadEvent(kind="speech_cancelled", rms=0.0)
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
        """Clear all active buffers and filter history without altering the noise floor."""
        self._active_frames.clear()
        self._staged_frames.clear()
        self._staged_speech_frames = 0
        self._staged_dip_frames = 0
        self._pre_roll.clear()
        self._highpass.reset()
        self._speaking = False
        self._gate_open = False
        self._speech_frames = 0
        self._silence_frames = 0

    def process_frame(self, frame_bytes: bytes, ai_speaking: bool = False) -> VadEvent:
        """Feed one 20 ms PCM16 frame and return any resulting VAD event."""
        rms = self._highpass.process_rms(frame_bytes)
        # Keep barge-in elevation only before speech onset is confirmed.
        open_threshold = self._current_threshold(ai_speaking and not self._speaking)
        is_speech = self._evaluate_gate(rms, open_threshold)

        if not self._speaking:
            return self._handle_idle_frame(frame_bytes, rms, is_speech, ai_speaking)
        return self._handle_active_frame(frame_bytes, rms, is_speech)

    def _discard_staged_to_preroll(self, frame_bytes: bytes) -> None:
        """Move unconfirmed onset frames back into pre-roll in chronological order."""
        if self._staged_frames:
            self._pre_roll.extend(self._staged_frames)
            self._staged_frames.clear()
        self._staged_speech_frames = 0
        self._staged_dip_frames = 0
        self._pre_roll.append(frame_bytes)

    def _promote_staged_to_speaking(self, rms: float, ai_speaking: bool) -> VadEvent:
        """Promote pre-roll and confirmed onset frames into an active utterance."""
        self._speaking = True
        self._speech_frames = self._staged_speech_frames
        self._silence_frames = 0
        self._active_frames = list(self._pre_roll) + self._staged_frames
        self._pre_roll.clear()
        self._staged_frames = []
        self._staged_speech_frames = 0
        self._staged_dip_frames = 0
        return VadEvent(kind="speech_start", rms=rms, barge_in=ai_speaking)

    def _can_bridge_onset_dip(self, confirm_frames: int) -> bool:
        """Allow brief consonant/AEC dips once real multi-frame onset speech has started."""
        if self._staged_speech_frames < MIN_SPEECH_FRAMES_FOR_DIP_GRACE:
            return False
        max_window = confirm_frames * 2 + self._onset_max_dip_frames
        within_dip_limit = self._staged_dip_frames < self._onset_max_dip_frames
        return within_dip_limit and len(self._staged_frames) < max_window

    def _handle_idle_silence(
        self,
        frame_bytes: bytes,
        rms: float,
        ai_speaking: bool,
        confirm_frames: int,
    ) -> VadEvent:
        """Preserve brief intra-word dips during onset staging or reset on real silence."""
        if self._can_bridge_onset_dip(confirm_frames):
            self._staged_dip_frames += 1
            self._staged_frames.append(frame_bytes)
            return VadEvent(kind="none", rms=rms)
        self._discard_staged_to_preroll(frame_bytes)
        if not ai_speaking:
            self._update_noise_floor(rms)
        return VadEvent(kind="none", rms=rms)

    def _handle_idle_frame(
        self,
        frame_bytes: bytes,
        rms: float,
        is_speech: bool,
        ai_speaking: bool,
    ) -> VadEvent:
        """Stage onset frames and require sustained speech before triggering start or barge-in."""
        confirm_frames = (
            self._barge_in_confirm_frames if ai_speaking else self._start_confirm_frames
        )
        if not is_speech:
            return self._handle_idle_silence(frame_bytes, rms, ai_speaking, confirm_frames)

        self._staged_frames.append(frame_bytes)
        self._staged_speech_frames += 1
        self._staged_dip_frames = 0
        if self._staged_speech_frames < confirm_frames:
            return VadEvent(kind="none", rms=rms)
        return self._promote_staged_to_speaking(rms, ai_speaking)

    def _handle_active_frame(
        self,
        frame_bytes: bytes,
        rms: float,
        is_speech: bool,
    ) -> VadEvent:
        """Append raw frames to the active utterance until trailing silence or max length."""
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
