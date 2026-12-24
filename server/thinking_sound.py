"""Synthesizes subtle, warm, click-free ambient thinking pulse PCM16 chunks."""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from typing import Final

import numpy as np

from server.config import (
    DEFAULT_TTS_SAMPLE_RATE,
    INPUT_SAMPLE_WIDTH,
    TTS_CHUNK_BYTES,
)

# Warm harmonic chord (E4, B4, E5) tuned to stay soft and audible on phone speakers
THINKING_BASE_HZ: Final[float] = 329.63
THINKING_FIFTH_HZ: Final[float] = 493.88
THINKING_OCTAVE_HZ: Final[float] = 659.25

# Harmonic weights sum to 1.0 so the unscaled wave stays strictly within [-1.0, 1.0]
THINKING_BASE_WEIGHT: Final[float] = 0.58
THINKING_FIFTH_WEIGHT: Final[float] = 0.30
THINKING_OCTAVE_WEIGHT: Final[float] = 0.12

# Low-volume ambient amplitude and gentle breathing cadence
THINKING_PEAK_AMPLITUDE: Final[float] = 0.042
THINKING_MAX_AMPLITUDE: Final[float] = 0.10
THINKING_LEAD_IN_SECONDS: Final[float] = 0.35
THINKING_PULSE_SECONDS: Final[float] = 0.80
THINKING_GAP_SECONDS: Final[float] = 1.40
THINKING_FADE_OUT_SECONDS: Final[float] = 0.025
PCM16_PEAK_INT: Final[float] = 32767.0


def _sanitize_sample_rate(sample_rate: int) -> int:
    """Return a safe positive PCM sample rate in Hz."""
    return sample_rate if sample_rate > 0 else DEFAULT_TTS_SAMPLE_RATE


def _align_chunk_bytes(chunk_bytes: int) -> int:
    """Ensure chunk byte size is positive and aligned to 16-bit PCM sample width."""
    aligned = chunk_bytes - (chunk_bytes % INPUT_SAMPLE_WIDTH)
    return max(INPUT_SAMPLE_WIDTH, aligned)


def chunk_duration_seconds(num_bytes: int, sample_rate: int) -> float:
    """Compute playback duration in seconds for mono PCM16 bytes."""
    if num_bytes <= 0:
        return 0.0
    safe_rate = _sanitize_sample_rate(sample_rate)
    return float(num_bytes) / float(safe_rate * INPUT_SAMPLE_WIDTH)


def synthesize_silence_pcm(sample_rate: int, duration_seconds: float) -> bytes:
    """Return zero-filled mono PCM16 silence bytes for the requested duration."""
    if duration_seconds <= 0.0:
        return b""
    safe_rate = _sanitize_sample_rate(sample_rate)
    num_samples = max(0, int(round(safe_rate * duration_seconds)))
    return bytes(num_samples * INPUT_SAMPLE_WIDTH)


def synthesize_thinking_pulse(
    sample_rate: int = DEFAULT_TTS_SAMPLE_RATE,
    pulse_seconds: float = THINKING_PULSE_SECONDS,
    peak_amplitude: float = THINKING_PEAK_AMPLITUDE,
) -> bytes:
    """Synthesize one click-free Hann-enveloped warm harmonic pulse as PCM16 bytes."""
    safe_rate = _sanitize_sample_rate(sample_rate)
    num_samples = max(2, int(round(safe_rate * max(0.05, pulse_seconds))))
    safe_amp = max(0.0, min(THINKING_MAX_AMPLITUDE, peak_amplitude))

    # Build a gentle harmonic blend shaped by an exact zero-endpoint Hann envelope.
    time_axis = np.arange(num_samples, dtype=np.float32) / float(safe_rate)
    two_pi = np.float32(2.0 * np.pi)
    wave = (
        THINKING_BASE_WEIGHT * np.sin(two_pi * THINKING_BASE_HZ * time_axis)
        + THINKING_FIFTH_WEIGHT * np.sin(two_pi * THINKING_FIFTH_HZ * time_axis)
        + THINKING_OCTAVE_WEIGHT * np.sin(two_pi * THINKING_OCTAVE_HZ * time_axis)
    )
    phase = np.linspace(0.0, 1.0, num_samples, dtype=np.float32)
    envelope = np.float32(0.5) * (np.float32(1.0) - np.cos(two_pi * phase))
    samples = np.clip(wave * envelope * np.float32(safe_amp), -1.0, 1.0)
    return (samples * PCM16_PEAK_INT).astype(np.int16).tobytes()


@lru_cache(maxsize=8)
def _cached_thinking_cycle(sample_rate: int) -> bytes:
    """Cache one ambient pulse plus quiet breathing gap per output sample rate."""
    pulse = synthesize_thinking_pulse(sample_rate=sample_rate)
    gap = synthesize_silence_pcm(sample_rate=sample_rate, duration_seconds=THINKING_GAP_SECONDS)
    return pulse + gap


def _apply_tail_fade_out(pcm_bytes: bytes, sample_rate: int) -> bytes:
    """Apply a short half-Hann fade-out so finite streams end smoothly without clicks."""
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    fade_samples = min(samples.size, max(2, int(round(sample_rate * THINKING_FADE_OUT_SECONDS))))
    if fade_samples <= 0:
        return pcm_bytes
    phase = np.linspace(0.0, 1.0, fade_samples, dtype=np.float32)
    fade_curve = np.float32(0.5) * (np.float32(1.0) + np.cos(np.float32(np.pi) * phase))
    samples[-fade_samples:] *= fade_curve
    return np.clip(samples, -PCM16_PEAK_INT, PCM16_PEAK_INT).astype(np.int16).tobytes()


def _build_finite_thinking_buffer(
    sample_rate: int,
    duration_seconds: float,
    lead_in_seconds: float,
) -> bytes:
    """Assemble a click-free finite PCM16 thinking-sound buffer for the given duration."""
    target_samples = int(round(sample_rate * duration_seconds))
    target_bytes = target_samples * INPUT_SAMPLE_WIDTH
    if target_bytes <= 0:
        return b""

    # Skip lead-in silence when the window is too short to hold a full pulse.
    use_lead_in = duration_seconds >= (lead_in_seconds + THINKING_PULSE_SECONDS)
    parts: list[bytes] = []
    collected = 0
    if use_lead_in and lead_in_seconds > 0.0:
        lead_pcm = synthesize_silence_pcm(sample_rate, lead_in_seconds)
        parts.append(lead_pcm)
        collected += len(lead_pcm)

    cycle = _cached_thinking_cycle(sample_rate)
    while collected < target_bytes:
        remaining = target_bytes - collected
        piece = cycle if len(cycle) <= remaining else cycle[:remaining]
        parts.append(piece)
        collected += len(piece)

    return _apply_tail_fade_out(b"".join(parts), sample_rate)


def iter_thinking_chunks(
    sample_rate: int = DEFAULT_TTS_SAMPLE_RATE,
    duration_seconds: float | None = None,
    chunk_bytes: int = TTS_CHUNK_BYTES,
    lead_in_seconds: float = THINKING_LEAD_IN_SECONDS,
) -> Iterator[bytes]:
    """Yield aligned PCM16 ambient thinking chunks for a finite duration or indefinitely."""
    safe_rate = _sanitize_sample_rate(sample_rate)
    safe_chunk = _align_chunk_bytes(chunk_bytes)

    if duration_seconds is not None:
        if duration_seconds <= 0.0:
            return
        pcm_buffer = _build_finite_thinking_buffer(safe_rate, duration_seconds, lead_in_seconds)
        for offset in range(0, len(pcm_buffer), safe_chunk):
            yield pcm_buffer[offset : offset + safe_chunk]
        return

    # Stream optional lead-in silence followed by repeating ambient pulse cycles.
    lead_pcm = synthesize_silence_pcm(safe_rate, lead_in_seconds)
    for offset in range(0, len(lead_pcm), safe_chunk):
        yield lead_pcm[offset : offset + safe_chunk]
    cycle = _cached_thinking_cycle(safe_rate)
    while True:
        for offset in range(0, len(cycle), safe_chunk):
            yield cycle[offset : offset + safe_chunk]
