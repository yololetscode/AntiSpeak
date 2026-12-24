"""Local speech-to-text engine powered by faster-whisper with toggleable CUDA/CPU."""

from __future__ import annotations

import ctypes
import gc
import logging
import os
from pathlib import Path
import sys
import threading
from typing import Final

import numpy as np

from server.config import INPUT_SAMPLE_RATE, PROJECT_ROOT
from server.runtime_settings import (
    RuntimeSettings,
    load_runtime_settings,
    save_runtime_settings,
)

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.stt")
MIN_AUDIO_SAMPLES: Final[int] = INPUT_SAMPLE_RATE // 4
WHISPER_BEAM_SIZE: Final[int] = 1
WHISPER_CPU_THREADS: Final[int] = max(4, min(8, os.cpu_count() or 4))
WHISPER_INITIAL_PROMPT: Final[str] = "Hey Gemini, Antigravity, AntiSpeak."
CUDA_COMPUTE_TYPES: Final[tuple[str, ...]] = ("int8_float16", "float16")

_cublas_probe_result: bool | None = None


def _candidate_nvidia_lib_dirs() -> list[Path]:
    """Locate pip-installed nvidia/cublas/lib and cuda_nvrtc/lib directories."""
    roots: list[Path] = []
    venv_site = PROJECT_ROOT / ".venv" / "lib"
    if venv_site.is_dir():
        for site_dir in venv_site.glob("python*/site-packages"):
            roots.append(site_dir)
    for entry in sys.path:
        if entry:
            roots.append(Path(entry))

    lib_dirs: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        for rel in ("nvidia/cuda_nvrtc/lib", "nvidia/cublas/lib"):
            candidate = root / rel
            if candidate.is_dir() and candidate not in seen:
                seen.add(candidate)
                lib_dirs.append(candidate)
    return lib_dirs


def _load_shared_lib(path: str | Path) -> bool:
    """Attempt to globally dlopen a shared library, returning False on failure."""
    try:
        ctypes.CDLL(str(path), mode=ctypes.RTLD_GLOBAL)
        return True
    except OSError:
        return False


def _preload_nvidia_cublas() -> bool:
    """Preload libcublas.so.12 (and dependencies) from .venv or system paths."""
    global _cublas_probe_result
    if _cublas_probe_result is not None:
        return _cublas_probe_result

    loaded = False
    for lib_dir in _candidate_nvidia_lib_dirs():
        for name in ("libnvrtc.so.12", "libcublasLt.so.12", "libcublas.so.12"):
            candidate = lib_dir / name
            if candidate.is_file() and _load_shared_lib(candidate) and name == "libcublas.so.12":
                loaded = True
    if not loaded:
        loaded = _load_shared_lib("libcublas.so.12")
    _cublas_probe_result = loaded
    return loaded


def _detect_cuda_available() -> bool:
    """Return True when cuBLAS 12 is loadable and at least one CUDA device exists."""
    if not _preload_nvidia_cublas():
        return False
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


class WhisperTranscriber:
    """Thread-safe faster-whisper wrapper with live GPU ON/OFF switching."""

    def __init__(
        self,
        model_name: str = "small",
        gpu_enabled: bool = True,
        settings_path: Path | None = None,
    ) -> None:
        self._model_name = model_name
        self._settings_path = settings_path
        if settings_path is not None:
            persisted = load_runtime_settings(settings_path)
            self._gpu_enabled = persisted.gpu_acceleration
        else:
            self._gpu_enabled = bool(gpu_enabled)
        self._gpu_available = _detect_cuda_available()
        self._model = None
        self._device = "unloaded"
        self._lock = threading.Lock()

    @property
    def device(self) -> str:
        """Active compute device name ('cuda', 'cpu', or 'unloaded')."""
        return self._device

    @property
    def gpu_enabled(self) -> bool:
        """Whether GPU acceleration is requested by the user."""
        return self._gpu_enabled

    @property
    def gpu_available(self) -> bool:
        """Whether a usable CUDA runtime and GPU were detected on this host."""
        return self._gpu_available

    def get_acceleration_state(self) -> dict[str, object]:
        """Return non-sensitive GPU acceleration telemetry for API clients."""
        return {
            "gpuEnabled": self._gpu_enabled,
            "gpuAvailable": self._gpu_available,
            "whisperDevice": self._device,
        }

    def ensure_loaded(self) -> None:
        """Lazily load the Whisper model once on first transcription request."""
        if self._model is not None:
            return
        with self._lock:
            if self._model is not None:
                return
            self._model, self._device = self._load_model()

    def _load_cpu_model(self) -> tuple[object, str]:
        """Load faster-whisper on CPU int8 using tuned worker thread count."""
        from faster_whisper import WhisperModel

        model = WhisperModel(
            self._model_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=WHISPER_CPU_THREADS,
            local_files_only=True,
        )
        LOGGER.info(
            "Loaded faster-whisper model '%s' on CPU (%d threads)",
            self._model_name,
            WHISPER_CPU_THREADS,
        )
        return model, "cpu"

    def _try_load_cuda_model(self) -> tuple[object, str] | None:
        """Try loading faster-whisper on CUDA with lightweight compute types."""
        from faster_whisper import WhisperModel

        for compute_type in CUDA_COMPUTE_TYPES:
            try:
                model = WhisperModel(
                    self._model_name,
                    device="cuda",
                    compute_type=compute_type,
                    local_files_only=True,
                )
                LOGGER.info(
                    "Loaded faster-whisper model '%s' on CUDA (%s)",
                    self._model_name,
                    compute_type,
                )
                return model, "cuda"
            except Exception as exc:
                LOGGER.warning(
                    "CUDA Whisper load (%s) failed: %s", compute_type, exc
                )
        return None

    def _load_model(self) -> tuple[object, str]:
        """Load on CUDA when enabled and available, otherwise CPU int8."""
        if not self._gpu_enabled or not self._gpu_available:
            return self._load_cpu_model()
        loaded = self._try_load_cuda_model()
        if loaded is not None:
            return loaded
        return self._load_cpu_model()

    def set_gpu_enabled(self, enabled: bool) -> dict[str, object]:
        """Persist GPU preference and reload Whisper immediately to apply/free VRAM."""
        target = bool(enabled)
        with self._lock:
            self._gpu_enabled = target
            if self._settings_path is not None:
                save_runtime_settings(
                    self._settings_path, RuntimeSettings(gpu_acceleration=target)
                )
            self._model = None
            gc.collect()
            self._model, self._device = self._load_model()
        return self.get_acceleration_state()

    def _run_transcribe(self, audio_f32: np.ndarray) -> str:
        """Execute Whisper inference on the currently loaded model."""
        with self._lock:
            segments, _ = self._model.transcribe(
                audio_f32,
                language="en",
                beam_size=WHISPER_BEAM_SIZE,
                vad_filter=False,
                condition_on_previous_text=False,
                initial_prompt=WHISPER_INITIAL_PROMPT,
            )
            return " ".join(seg.text.strip() for seg in segments).strip()

    def _switch_to_cpu(self) -> None:
        """Reload Whisper on CPU int8 when CUDA runtime libraries fail at inference."""
        with self._lock:
            self._model = None
            gc.collect()
            self._model, self._device = self._load_cpu_model()

    def transcribe_pcm16(self, pcm_bytes: bytes) -> str:
        """Transcribe 16 kHz mono 16-bit PCM bytes into plain text."""
        if not pcm_bytes:
            return ""
        audio_i16 = np.frombuffer(pcm_bytes, dtype=np.int16)
        if audio_i16.size < MIN_AUDIO_SAMPLES:
            return ""
        audio_f32 = audio_i16.astype(np.float32) / 32768.0
        self.ensure_loaded()
        try:
            return self._run_transcribe(audio_f32)
        except Exception as exc:
            if self._device != "cuda":
                raise
            LOGGER.warning("CUDA Whisper inference failed (%s); falling back to CPU", exc)
            self._switch_to_cpu()
            return self._run_transcribe(audio_f32)
