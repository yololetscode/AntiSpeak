"""Local neural TTS supporting Kokoro-82M HD ONNX, Piper ONNX, and optional edge-tts."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator
import io
import logging
from pathlib import Path
import re
import threading
from typing import Any, Final
import wave

import numpy as np

from server.config import DEFAULT_TTS_SAMPLE_RATE, TTS_CHUNK_BYTES
from server.voice_catalog import (
    KOKORO_VOICES_FILENAME,
    STYLE_PRESETS,
    VoiceOption,
    VoiceSettings,
    discover_installed_voices,
    get_style_label,
    load_voice_settings,
    resolve_voice_settings,
    save_voice_settings,
)

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.tts")
DEFAULT_EDGE_VOICE: Final[str] = "en-US-AriaNeural"
KOKORO_SAMPLE_RATE: Final[int] = 24000
MAX_CACHED_VOICES: Final[int] = 2
CANCEL_WORKER_WAIT_SECONDS: Final[float] = 0.05
SENTENCE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[.!?])\s+")
DEFAULT_PREVIEW_TEXT: Final[str] = (
    "Hello! This is a preview of my current AntiSpeak voice style."
)


def _split_sentences(text: str) -> list[str]:
    """Split text into natural sentence chunks for responsive streaming synthesis."""
    cleaned = text.strip()
    if not cleaned:
        return []
    parts = [segment.strip() for segment in SENTENCE_SPLIT_RE.split(cleaned)]
    return [part for part in parts if part]


def _float32_to_pcm16(samples: np.ndarray) -> bytes:
    """Convert normalized float32 audio samples into little-endian 16-bit PCM bytes."""
    clipped = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    return (clipped * 32767.0).astype(np.int16).tobytes()


def _safe_enqueue(
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[bytes | None],
    item: bytes | None,
) -> None:
    """Push a chunk onto the asyncio queue without crashing if the loop closed."""
    if loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(queue.put_nowait, item)
    except RuntimeError:
        pass


class SpeechSynthesizer:
    """Synthesizes spoken text to raw 16-bit mono PCM chunks or WAV preview bytes."""

    def __init__(
        self,
        piper_model_path: Path,
        engine: str = "piper",
        settings_path: Path | None = None,
        models_dir: Path | None = None,
        kokoro_models_dir: Path | None = None,
    ) -> None:
        self._default_model_path = piper_model_path
        self._models_dir = models_dir or piper_model_path.parent
        self._kokoro_models_dir = kokoro_models_dir
        self._settings_path = settings_path
        self._engine = engine if engine in ("piper", "edge") else "piper"
        self._settings: VoiceSettings = load_voice_settings(
            settings_path=self._settings_path,
            default_model_path=self._default_model_path,
            models_dir=self._models_dir,
            kokoro_dir=self._kokoro_models_dir,
        )
        self._voice_cache: OrderedDict[str, tuple[Any, int]] = OrderedDict()
        self._kokoro: Any | None = None
        self._kokoro_model_path: Path | None = None
        self._sample_rate = DEFAULT_TTS_SAMPLE_RATE
        self._lock = threading.Lock()

    @property
    def engine(self) -> str:
        """Configured TTS engine name (reflects active Kokoro voice when selected)."""
        if self._engine == "edge":
            return "edge"
        try:
            return self._find_voice_option(self._settings.voice_id).engine
        except ValueError:
            return self._engine

    @property
    def sample_rate(self) -> int:
        """Output PCM sample rate in Hz."""
        return self._sample_rate

    def _get_installed_voices(self) -> list[VoiceOption]:
        """Discover currently installed Kokoro HD and Piper ONNX voices."""
        voices = discover_installed_voices(
            self._models_dir, kokoro_dir=self._kokoro_models_dir
        )
        if voices or not self._default_model_path.is_file():
            return voices
        return [
            VoiceOption(
                id=self._default_model_path.stem,
                label=self._default_model_path.stem,
                accent="Local",
                tone="Default",
                description="Configured default Piper voice",
                model_path=self._default_model_path,
            )
        ]

    def _find_voice_option(self, voice_id: str) -> VoiceOption:
        """Resolve an installed VoiceOption by ID or raise ValueError."""
        for option in self._get_installed_voices():
            if option.id == voice_id:
                return option
        raise ValueError(f"Unknown or uninstalled voice: {voice_id}")

    def get_voice_state(self) -> dict[str, Any]:
        """Return active voice settings, installed voices, and style presets."""
        settings = self._settings
        installed = self._get_installed_voices()
        active_label = settings.voice_id
        active_engine = self._engine
        for option in installed:
            if option.id == settings.voice_id:
                active_label = option.label
                active_engine = option.engine
                break
        return {
            "engine": active_engine,
            "active": {
                "voiceId": settings.voice_id,
                "voiceLabel": active_label,
                "engine": active_engine,
                "styleId": settings.style_id,
                "styleLabel": get_style_label(settings.style_id),
                "speed": settings.speed,
                "expressiveness": settings.expressiveness,
                "cadence": settings.cadence,
            },
            "voices": [voice.to_dict() for voice in installed],
            "presets": [preset.to_dict() for preset in STYLE_PRESETS],
        }

    def _load_piper_voice_locked(self, option: VoiceOption) -> tuple[Any, int]:
        """Load and cache a PiperVoice instance (caller must hold self._lock)."""
        cached = self._voice_cache.get(option.id)
        if cached is not None:
            self._voice_cache.move_to_end(option.id)
            return cached

        from piper_tts import PiperVoice

        if not option.model_path.exists():
            raise FileNotFoundError(f"Piper model missing: {option.model_path}")
        voice = PiperVoice.load(str(option.model_path))
        config = getattr(voice, "config", None)
        sample_rate = int(getattr(config, "sample_rate", DEFAULT_TTS_SAMPLE_RATE))
        self._voice_cache[option.id] = (voice, sample_rate)
        while len(self._voice_cache) > MAX_CACHED_VOICES:
            evicted_id, _ = self._voice_cache.popitem(last=False)
            LOGGER.debug("Evicted Piper voice %s from cache", evicted_id)
        LOGGER.info("Loaded Piper voice %s (%d Hz)", option.model_path.name, sample_rate)
        return voice, sample_rate

    def _load_kokoro_locked(self, option: VoiceOption) -> tuple[Any, int]:
        """Load and cache the Kokoro-82M ONNX engine (caller must hold self._lock)."""
        if self._kokoro is not None and self._kokoro_model_path == option.model_path:
            return self._kokoro, KOKORO_SAMPLE_RATE

        from kokoro_onnx import Kokoro

        voices_path = option.model_path.parent / KOKORO_VOICES_FILENAME
        if not option.model_path.is_file() or not voices_path.is_file():
            raise FileNotFoundError(f"Kokoro model files missing in {option.model_path.parent}")
        kokoro = Kokoro(str(option.model_path), str(voices_path))
        self._kokoro = kokoro
        self._kokoro_model_path = option.model_path
        LOGGER.info("Loaded Kokoro model %s (%d Hz)", option.model_path.name, KOKORO_SAMPLE_RATE)
        return kokoro, KOKORO_SAMPLE_RATE

    def _build_syn_config(self, settings: VoiceSettings) -> Any:
        """Build a Piper SynthesisConfig from normalized VoiceSettings."""
        from piper_tts.config import SynthesisConfig

        return SynthesisConfig(
            length_scale=round(1.0 / settings.speed, 3),
            noise_scale=settings.expressiveness,
            noise_w_scale=settings.cadence,
        )

    def _synthesize_kokoro_sentence(
        self,
        kokoro: Any,
        option: VoiceOption,
        text: str,
        speed: float,
    ) -> tuple[bytes, int]:
        """Synthesize one sentence using Kokoro-82M and return PCM16 bytes."""
        samples, sample_rate = kokoro.create(
            text,
            voice=option.kokoro_voice or "af_heart",
            speed=speed,
            lang=option.kokoro_lang,
        )
        return _float32_to_pcm16(samples), int(sample_rate)

    def _synthesize_sync(self, text: str, settings: VoiceSettings) -> tuple[bytes, int]:
        """Run Kokoro or Piper synthesis synchronously in a worker thread."""
        option = self._find_voice_option(settings.voice_id)
        with self._lock:
            if option.engine == "kokoro":
                kokoro, sample_rate = self._load_kokoro_locked(option)
                pcm, sample_rate = self._synthesize_kokoro_sentence(
                    kokoro, option, text, settings.speed
                )
            else:
                syn_config = self._build_syn_config(settings)
                voice, sample_rate = self._load_piper_voice_locked(option)
                raw_parts: list[bytes] = []
                for chunk in voice.synthesize(text, syn_config=syn_config):
                    sample_rate = int(getattr(chunk, "sample_rate", sample_rate))
                    raw_parts.append(chunk.audio_int16_bytes)
                pcm = b"".join(raw_parts)
            if settings.voice_id == self._settings.voice_id:
                self._sample_rate = sample_rate
            return pcm, sample_rate

    def _warm_voice_sync(self, voice_id: str) -> int:
        """Pre-load the selected voice model and return its sample rate."""
        option = self._find_voice_option(voice_id)
        with self._lock:
            if option.engine == "kokoro":
                _, sample_rate = self._load_kokoro_locked(option)
            else:
                _, sample_rate = self._load_piper_voice_locked(option)
            if voice_id == self._settings.voice_id:
                self._sample_rate = sample_rate
            return sample_rate

    async def update_voice_settings(
        self,
        voice_id: str,
        style_id: str = "natural",
        speed: float | None = None,
        expressiveness: float | None = None,
    ) -> dict[str, Any]:
        """Validate, persist, pre-warm, and activate new voice settings."""
        installed = self._get_installed_voices()
        new_settings = resolve_voice_settings(
            installed_voices=installed,
            voice_id=voice_id,
            style_id=style_id,
            speed=speed,
            expressiveness=expressiveness,
        )
        self._settings = new_settings
        if self._settings_path is not None:
            save_voice_settings(self._settings_path, new_settings)
        if self._engine != "edge":
            await asyncio.to_thread(self._warm_voice_sync, new_settings.voice_id)
        return self.get_voice_state()

    def warm_active_voice(self) -> None:
        """Pre-load the currently selected local voice into memory."""
        if self._engine != "edge":
            self._warm_voice_sync(self._settings.voice_id)

    def _emit_pcm_chunks(
        self,
        pcm: bytes,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[bytes | None],
        cancel_event: threading.Event,
    ) -> None:
        """Slice PCM bytes into WebSocket-sized chunks, aborting immediately on cancel."""
        for offset in range(0, len(pcm), TTS_CHUNK_BYTES):
            if cancel_event.is_set():
                return
            _safe_enqueue(loop, queue, pcm[offset : offset + TTS_CHUNK_BYTES])

    def _synthesize_stream_sync(
        self,
        text: str,
        settings: VoiceSettings,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[bytes | None],
        cancel_event: threading.Event,
    ) -> None:
        """Stream synthesized Kokoro/Piper PCM chunks with cooperative cancellation."""
        try:
            if cancel_event.is_set():
                return
            option = self._find_voice_option(settings.voice_id)
            with self._lock:
                if cancel_event.is_set():
                    return
                if option.engine == "kokoro":
                    sample_rate = self._stream_kokoro_locked(
                        option, text, settings.speed, loop, queue, cancel_event
                    )
                else:
                    sample_rate = self._stream_piper_locked(
                        option, text, settings, loop, queue, cancel_event
                    )
                if settings.voice_id == self._settings.voice_id:
                    self._sample_rate = sample_rate
        finally:
            _safe_enqueue(loop, queue, None)

    def _stream_kokoro_locked(
        self,
        option: VoiceOption,
        text: str,
        speed: float,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[bytes | None],
        cancel_event: threading.Event,
    ) -> int:
        """Stream Kokoro audio sentence-by-sentence (caller holds self._lock)."""
        kokoro, sample_rate = self._load_kokoro_locked(option)
        for sentence in _split_sentences(text):
            if cancel_event.is_set():
                break
            pcm, sample_rate = self._synthesize_kokoro_sentence(
                kokoro, option, sentence, speed
            )
            self._emit_pcm_chunks(pcm, loop, queue, cancel_event)
        return sample_rate

    def _stream_piper_locked(
        self,
        option: VoiceOption,
        text: str,
        settings: VoiceSettings,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[bytes | None],
        cancel_event: threading.Event,
    ) -> int:
        """Stream Piper audio chunk-by-chunk (caller holds self._lock)."""
        syn_config = self._build_syn_config(settings)
        voice, sample_rate = self._load_piper_voice_locked(option)
        for chunk in voice.synthesize(text, syn_config=syn_config):
            if cancel_event.is_set():
                break
            sample_rate = int(getattr(chunk, "sample_rate", sample_rate))
            self._emit_pcm_chunks(chunk.audio_int16_bytes, loop, queue, cancel_event)
        return sample_rate

    async def synthesize_pcm_stream(self, text: str) -> tuple[int, AsyncIterator[bytes]]:
        """Return (sample_rate, async_pcm_chunks) for the requested spoken text."""
        if self._engine == "edge":
            pcm_bytes, sample_rate = await self._synthesize_edge(text)
            return sample_rate, _iter_chunks(pcm_bytes, TTS_CHUNK_BYTES)
        settings = self._settings
        sample_rate = await asyncio.to_thread(self._warm_voice_sync, settings.voice_id)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        cancel_event = threading.Event()
        worker = asyncio.create_task(
            asyncio.to_thread(
                self._synthesize_stream_sync, text, settings, loop, queue, cancel_event
            )
        )
        return sample_rate, _iter_queue_chunks(queue, worker, cancel_event)

    async def synthesize_preview_wav(
        self,
        text: str | None = None,
        voice_id: str | None = None,
        style_id: str | None = None,
        speed: float | None = None,
        expressiveness: float | None = None,
    ) -> bytes:
        """Synthesize a WAV preview without mutating persisted active settings."""
        spoken = (text or DEFAULT_PREVIEW_TEXT).strip() or DEFAULT_PREVIEW_TEXT
        current = self._settings
        installed = self._get_installed_voices()
        preview_settings = resolve_voice_settings(
            installed_voices=installed,
            voice_id=voice_id or current.voice_id,
            style_id=style_id or current.style_id,
            speed=current.speed if speed is None else speed,
            expressiveness=current.expressiveness if expressiveness is None else expressiveness,
        )
        if self._engine == "edge":
            pcm_bytes, sample_rate = await self._synthesize_edge(spoken)
        else:
            pcm_bytes, sample_rate = await asyncio.to_thread(
                self._synthesize_sync, spoken, preview_settings
            )
        return _wrap_pcm16_wav(pcm_bytes, sample_rate)

    async def _synthesize_edge(self, text: str) -> tuple[bytes, int]:
        """Optional edge-tts synthesis converted to 22050 Hz PCM16 via ffmpeg."""
        import edge_tts

        communicate = edge_tts.Communicate(text, DEFAULT_EDGE_VOICE)
        mp3_parts: list[bytes] = []
        async for item in communicate.stream():
            if item.get("type") == "audio":
                mp3_parts.append(item["data"])
        mp3_data = b"".join(mp3_parts)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "wav",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            str(DEFAULT_TTS_SAMPLE_RATE),
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        wav_bytes, _ = await proc.communicate(input=mp3_data)
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            return reader.readframes(reader.getnframes()), reader.getframerate()


def _wrap_pcm16_wav(pcm_bytes: bytes, sample_rate: int) -> bytes:
    """Wrap raw mono 16-bit PCM bytes into a standard RIFF WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(pcm_bytes)
    return buffer.getvalue()


async def _iter_chunks(data: bytes, chunk_size: int) -> AsyncIterator[bytes]:
    """Yield fixed-size PCM byte slices, yielding control between chunks."""
    for offset in range(0, len(data), chunk_size):
        yield data[offset : offset + chunk_size]
        await asyncio.sleep(0)


def _consume_worker_result(task: asyncio.Task[None]) -> None:
    """Suppress unhandled-exception warnings if a cancelled TTS thread finishes later."""
    if task.cancelled():
        return
    task.exception()


async def _iter_queue_chunks(
    queue: asyncio.Queue[bytes | None],
    worker: asyncio.Task[None],
    cancel_event: threading.Event,
) -> AsyncIterator[bytes]:
    """Yield streamed PCM chunks and cooperatively stop the worker on cancellation."""
    try:
        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            yield chunk
        await worker
    finally:
        cancel_event.set()
        if worker.done():
            await asyncio.gather(worker, return_exceptions=True)
        else:
            # Avoid blocking barge-in while an ONNX worker thread finishes one sentence.
            worker.add_done_callback(_consume_worker_result)
            try:
                await asyncio.wait_for(
                    asyncio.shield(worker), timeout=CANCEL_WORKER_WAIT_SECONDS
                )
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
