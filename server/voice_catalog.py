"""Voice model discovery, speaking-style presets, and persistent settings."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
from typing import Any, Final

from server.config import SECRET_FILE_MODE

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.voice_catalog")

# Deterministic parameter bounds for TTS synthesis tuning
MIN_SPEED: Final[float] = 0.75
MAX_SPEED: Final[float] = 1.40
MIN_EXPRESSIVENESS: Final[float] = 0.20
MAX_EXPRESSIVENESS: Final[float] = 1.00
DEFAULT_CADENCE: Final[float] = 0.80
DEFAULT_STYLE_ID: Final[str] = "natural"
CUSTOM_STYLE_ID: Final[str] = "custom"
CUSTOM_STYLE_LABEL: Final[str] = "Custom"
MATCH_TOLERANCE: Final[float] = 0.005

KOKORO_MODEL_CANDIDATES: Final[tuple[str, ...]] = (
    "kokoro-v1.0.int8.onnx",
    "kokoro-v1.0.onnx",
)
KOKORO_VOICES_FILENAME: Final[str] = "voices-v1.0.bin"

# Curated Kokoro-82M HD voices: voice_id -> (kokoro_name, label, accent, tone, desc, lang)
KOKORO_VOICES: Final[dict[str, tuple[str, str, str, str, str, str]]] = {
    "kokoro:af_heart": ("af_heart", "Heart", "US English", "Warm Female · Kokoro HD", "Natural conversational cadence & warmth", "en-us"),
    "kokoro:af_bella": ("af_bella", "Bella", "US English", "Smooth Female · Kokoro HD", "Fluid, expressive human intonation", "en-us"),
    "kokoro:af_nova": ("af_nova", "Nova", "US English", "Bright Female · Kokoro HD", "Crisp, energetic assistant", "en-us"),
    "kokoro:am_michael": ("am_michael", "Michael", "US English", "Warm Male · Kokoro HD", "Natural baritone with fluid pacing", "en-us"),
    "kokoro:am_fenrir": ("am_fenrir", "Fenrir", "US English", "Deep Male · Kokoro HD", "Grounded, confident voice", "en-us"),
    "kokoro:bf_emma": ("bf_emma", "Emma", "British English", "Refined Female · Kokoro HD", "Natural UK prosody & cadence", "en-gb"),
    "kokoro:bm_george": ("bm_george", "George", "British English", "Classic Male · Kokoro HD", "Warm, articulate British delivery", "en-gb"),
    "kokoro:bm_fable": ("bm_fable", "Fable", "British English", "Expressive Male · Kokoro HD", "Dynamic, lively storytelling tone", "en-gb"),
}

# Curated Piper voice catalog: voice_id -> (label, accent, tone, description)
KNOWN_VOICES: Final[dict[str, tuple[str, str, str, str]]] = {
    "en_US-lessac-medium": ("Lessac", "US English", "Balanced Female", "Clear, neutral studio narration"),
    "en_US-amy-medium": ("Amy", "US English", "Warm Female", "Friendly, conversational tone"),
    "en_US-ryan-medium": ("Ryan", "US English", "Clear Male", "Articulate, energetic assistant"),
    "en_US-joe-medium": ("Joe", "US English", "Deep Male", "Steady, low-pitched delivery"),
    "en_GB-cori-medium": ("Cori", "British English", "Expressive Female", "Lively, natural UK cadence"),
    "en_GB-alan-medium": ("Alan", "British English", "Crisp Male", "Measured, refined British voice"),
}
KNOWN_VOICE_ORDER: Final[dict[str, int]] = {
    voice_id: idx for idx, voice_id in enumerate(KNOWN_VOICES)
}


@dataclass(frozen=True)
class VoiceOption:
    """Metadata describing an installed local Piper or Kokoro voice model."""

    id: str
    label: str
    accent: str
    tone: str
    description: str
    model_path: Path
    engine: str = "piper"
    kokoro_voice: str | None = None
    kokoro_lang: str = "en-us"

    def to_dict(self) -> dict[str, str]:
        """Serialize public metadata for the loopback dashboard API."""
        return {
            "id": self.id,
            "label": self.label,
            "accent": self.accent,
            "tone": self.tone,
            "description": self.description,
            "engine": self.engine,
        }


@dataclass(frozen=True)
class VoiceStylePreset:
    """Named speaking-style preset mapped to TTS speed and expressiveness parameters."""

    id: str
    label: str
    description: str
    speed: float
    expressiveness: float
    cadence: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize preset definition for the loopback dashboard API."""
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "speed": self.speed,
            "expressiveness": self.expressiveness,
            "cadence": self.cadence,
        }


@dataclass(frozen=True)
class VoiceSettings:
    """Active voice character and speaking-style parameters."""

    voice_id: str
    style_id: str
    speed: float
    expressiveness: float
    cadence: float


STYLE_PRESETS: Final[tuple[VoiceStylePreset, ...]] = (
    VoiceStylePreset("natural", "Natural", "Balanced everyday pacing", 1.00, 0.67, 0.80),
    VoiceStylePreset("crisp", "Crisp & Fast", "Quick, concise assistant cadence", 1.15, 0.50, 0.65),
    VoiceStylePreset("calm", "Calm & Measured", "Slower, relaxed tone", 0.90, 0.45, 0.60),
    VoiceStylePreset("expressive", "Expressive", "Livelier pitch and emphasis", 1.04, 0.85, 0.95),
)
PRESET_BY_ID: Final[dict[str, VoiceStylePreset]] = {preset.id: preset for preset in STYLE_PRESETS}


def _clamp(value: float, low: float, high: float) -> float:
    """Clamp a floating-point value to the inclusive [low, high] range."""
    return round(max(low, min(high, value)), 2)


def _format_unknown_label(voice_id: str) -> str:
    """Generate a readable label for user-added Piper voice filenames."""
    return voice_id.replace("_", " ").replace("-", " ").title()


def discover_kokoro_voices(kokoro_dir: Path | None) -> list[VoiceOption]:
    """Return curated Kokoro-82M HD voices when the ONNX model and voice pack exist."""
    if kokoro_dir is None or not kokoro_dir.is_dir():
        return []
    voices_bin = kokoro_dir / KOKORO_VOICES_FILENAME
    if not voices_bin.is_file():
        return []
    model_path = next(
        (kokoro_dir / name for name in KOKORO_MODEL_CANDIDATES if (kokoro_dir / name).is_file()),
        None,
    )
    if model_path is None:
        return []
    return [
        VoiceOption(
            id=voice_id,
            label=label,
            accent=accent,
            tone=tone,
            description=description,
            model_path=model_path,
            engine="kokoro",
            kokoro_voice=kokoro_name,
            kokoro_lang=lang,
        )
        for voice_id, (kokoro_name, label, accent, tone, description, lang) in KOKORO_VOICES.items()
    ]


def _discover_piper_voices(models_dir: Path) -> list[VoiceOption]:
    """Scan models_dir for valid Piper .onnx/.onnx.json voice pairs."""
    if not models_dir.is_dir():
        return []
    found: list[VoiceOption] = []
    for model_path in models_dir.glob("*.onnx"):
        if not model_path.with_suffix(".onnx.json").is_file():
            continue
        voice_id = model_path.stem
        meta = KNOWN_VOICES.get(voice_id)
        if meta is not None:
            label, accent, tone, description = meta
        else:
            label, accent, tone, description = (
                _format_unknown_label(voice_id),
                "Custom",
                "Local Voice",
                "User-installed Piper ONNX voice",
            )
        found.append(VoiceOption(voice_id, label, accent, tone, description, model_path))
    found.sort(key=lambda item: (KNOWN_VOICE_ORDER.get(item.id, len(KNOWN_VOICES)), item.id))
    return found


def discover_installed_voices(
    models_dir: Path,
    kokoro_dir: Path | None = None,
) -> list[VoiceOption]:
    """Return installed Kokoro HD voices followed by installed Piper ONNX voices."""
    return discover_kokoro_voices(kokoro_dir) + _discover_piper_voices(models_dir)


def get_style_label(style_id: str) -> str:
    """Return the display label for a preset or custom style ID."""
    preset = PRESET_BY_ID.get(style_id)
    return preset.label if preset is not None else CUSTOM_STYLE_LABEL


def _match_preset(speed: float, expressiveness: float) -> VoiceStylePreset | None:
    """Find a preset matching the provided speed and expressiveness values."""
    for preset in STYLE_PRESETS:
        speed_ok = abs(preset.speed - speed) <= MATCH_TOLERANCE
        expr_ok = abs(preset.expressiveness - expressiveness) <= MATCH_TOLERANCE
        if speed_ok and expr_ok:
            return preset
    return None


def resolve_voice_settings(
    installed_voices: list[VoiceOption],
    voice_id: str,
    style_id: str = DEFAULT_STYLE_ID,
    speed: float | None = None,
    expressiveness: float | None = None,
) -> VoiceSettings:
    """Validate and resolve requested voice settings against installed models."""
    installed_ids = {voice.id for voice in installed_voices}
    clean_voice_id = voice_id.strip()
    if clean_voice_id not in installed_ids:
        raise ValueError(f"Unknown or uninstalled voice: {clean_voice_id}")

    preset = PRESET_BY_ID.get(style_id.strip().lower())
    base_preset = preset or PRESET_BY_ID[DEFAULT_STYLE_ID]
    final_speed = _clamp(base_preset.speed if speed is None else float(speed), MIN_SPEED, MAX_SPEED)
    final_expr = _clamp(
        base_preset.expressiveness if expressiveness is None else float(expressiveness),
        MIN_EXPRESSIVENESS,
        MAX_EXPRESSIVENESS,
    )
    matched = _match_preset(final_speed, final_expr)
    final_style_id = matched.id if matched is not None else CUSTOM_STYLE_ID
    final_cadence = matched.cadence if matched is not None else DEFAULT_CADENCE
    return VoiceSettings(
        voice_id=clean_voice_id,
        style_id=final_style_id,
        speed=final_speed,
        expressiveness=final_expr,
        cadence=final_cadence,
    )


def default_voice_settings(default_model_path: Path) -> VoiceSettings:
    """Build default VoiceSettings pointing to the configured default model."""
    preset = PRESET_BY_ID[DEFAULT_STYLE_ID]
    return VoiceSettings(
        voice_id=default_model_path.stem,
        style_id=preset.id,
        speed=preset.speed,
        expressiveness=preset.expressiveness,
        cadence=preset.cadence,
    )


def load_voice_settings(
    settings_path: Path | None,
    default_model_path: Path,
    models_dir: Path,
    kokoro_dir: Path | None = None,
) -> VoiceSettings:
    """Load persisted voice settings or fall back cleanly to defaults."""
    fallback = default_voice_settings(default_model_path)
    if settings_path is None or not settings_path.is_file():
        return fallback
    installed = discover_installed_voices(models_dir, kokoro_dir=kokoro_dir)
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        return resolve_voice_settings(
            installed_voices=installed,
            voice_id=str(raw.get("voiceId", fallback.voice_id)),
            style_id=str(raw.get("styleId", fallback.style_id)),
            speed=raw.get("speed"),
            expressiveness=raw.get("expressiveness"),
        )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        LOGGER.warning("Ignoring invalid voice settings file %s: %s", settings_path, exc)
        return fallback


def save_voice_settings(settings_path: Path, settings: VoiceSettings) -> None:
    """Atomically write voice settings JSON with owner-only permissions."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "voiceId": settings.voice_id,
        "styleId": settings.style_id,
        "speed": settings.speed,
        "expressiveness": settings.expressiveness,
        "cadence": settings.cadence,
    }
    tmp_path = settings_path.with_suffix(".json.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, SECRET_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    os.replace(tmp_path, settings_path)
    os.chmod(settings_path, SECRET_FILE_MODE)
