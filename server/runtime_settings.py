"""Persistent runtime preferences (GPU, Antigravity models, auto-compaction) with 0600 mode."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Final

from server.antigravity_models import (
    DEFAULT_CODING_EFFORT_ID,
    DEFAULT_CODING_MODEL_ID,
    DEFAULT_TALK_EFFORT_ID,
    DEFAULT_TALK_MODEL_ID,
    normalize_antigravity_selection,
)
from server.config import SECRET_FILE_MODE
from server.context_compactor import (
    DEFAULT_COMPACT_ENABLED,
    DEFAULT_COMPACT_IDLE_MINUTES,
    DEFAULT_COMPACT_TARGET_RATIO,
    DEFAULT_COMPACT_TURN_THRESHOLD,
    DEFAULT_RECENT_TURNS_KEEP,
    CompactionSettings,
    normalize_compaction_settings,
)

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.runtime_settings")
DEFAULT_GPU_ACCELERATION: Final[bool] = True
_SETTINGS_IO_LOCK: Final[threading.Lock] = threading.Lock()


@dataclass(frozen=True)
class RuntimeSettings:
    """Immutable runtime preferences persisted between server restarts."""

    gpu_acceleration: bool = DEFAULT_GPU_ACCELERATION
    talk_model: str = DEFAULT_TALK_MODEL_ID
    talk_effort: str = DEFAULT_TALK_EFFORT_ID
    coding_model: str = DEFAULT_CODING_MODEL_ID
    coding_effort: str = DEFAULT_CODING_EFFORT_ID
    auto_compact_enabled: bool = DEFAULT_COMPACT_ENABLED
    auto_compact_turn_threshold: int = DEFAULT_COMPACT_TURN_THRESHOLD
    auto_compact_idle_minutes: float = DEFAULT_COMPACT_IDLE_MINUTES
    auto_compact_target_ratio: float = DEFAULT_COMPACT_TARGET_RATIO
    auto_compact_recent_turns: int = DEFAULT_RECENT_TURNS_KEEP

    def to_compaction_settings(self) -> CompactionSettings:
        """Build a validated CompactionSettings view from persisted runtime fields."""
        return normalize_compaction_settings(
            enabled=self.auto_compact_enabled,
            turn_threshold=self.auto_compact_turn_threshold,
            idle_minutes=self.auto_compact_idle_minutes,
            target_ratio=self.auto_compact_target_ratio,
            recent_turns_to_keep=self.auto_compact_recent_turns,
        )


def _parse_settings_dict(raw: dict[str, Any]) -> RuntimeSettings:
    """Convert raw JSON settings dict into validated RuntimeSettings."""
    gpu_enabled = raw.get("gpuAcceleration", DEFAULT_GPU_ACCELERATION)
    talk_model, talk_effort, coding_model, coding_effort = normalize_antigravity_selection(
        raw.get("talkModel"),
        raw.get("talkEffort"),
        raw.get("codingModel"),
        raw.get("codingEffort"),
    )
    compaction = normalize_compaction_settings(
        enabled=raw.get("autoCompactEnabled", DEFAULT_COMPACT_ENABLED),
        turn_threshold=raw.get("autoCompactTurnThreshold", DEFAULT_COMPACT_TURN_THRESHOLD),
        idle_minutes=raw.get("autoCompactIdleMinutes", DEFAULT_COMPACT_IDLE_MINUTES),
        target_ratio=raw.get("autoCompactTargetRatio", DEFAULT_COMPACT_TARGET_RATIO),
        recent_turns_to_keep=raw.get("autoCompactRecentTurns", DEFAULT_RECENT_TURNS_KEEP),
    )
    return RuntimeSettings(
        gpu_acceleration=bool(gpu_enabled),
        talk_model=talk_model,
        talk_effort=talk_effort,
        coding_model=coding_model,
        coding_effort=coding_effort,
        auto_compact_enabled=compaction.enabled,
        auto_compact_turn_threshold=compaction.turn_threshold,
        auto_compact_idle_minutes=compaction.idle_minutes,
        auto_compact_target_ratio=compaction.target_ratio,
        auto_compact_recent_turns=compaction.recent_turns_to_keep,
    )


def load_runtime_settings(settings_path: Path | None) -> RuntimeSettings:
    """Load persisted runtime settings, falling back safely to defaults."""
    if settings_path is None or not settings_path.is_file():
        return RuntimeSettings()
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return RuntimeSettings()
        return _parse_settings_dict(raw)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        LOGGER.warning("Ignoring invalid runtime settings %s: %s", settings_path, exc)
        return RuntimeSettings()


def _write_settings_locked(settings_path: Path, settings: RuntimeSettings) -> None:
    """Atomically write runtime settings JSON while caller holds _SETTINGS_IO_LOCK."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "gpuAcceleration": settings.gpu_acceleration,
        "talkModel": settings.talk_model,
        "talkEffort": settings.talk_effort,
        "codingModel": settings.coding_model,
        "codingEffort": settings.coding_effort,
        "autoCompactEnabled": settings.auto_compact_enabled,
        "autoCompactTurnThreshold": settings.auto_compact_turn_threshold,
        "autoCompactIdleMinutes": settings.auto_compact_idle_minutes,
        "autoCompactTargetRatio": settings.auto_compact_target_ratio,
        "autoCompactRecentTurns": settings.auto_compact_recent_turns,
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


def save_runtime_settings(settings_path: Path, settings: RuntimeSettings) -> None:
    """Atomically write runtime settings JSON with owner-only permissions."""
    with _SETTINGS_IO_LOCK:
        _write_settings_locked(settings_path, settings)


def update_runtime_settings(settings_path: Path, **changes: Any) -> RuntimeSettings:
    """Merge selected fields into persisted runtime settings without clobbering siblings."""
    with _SETTINGS_IO_LOCK:
        current = load_runtime_settings(settings_path)
        candidate = replace(current, **changes)
        talk_model, talk_effort, coding_model, coding_effort = normalize_antigravity_selection(
            candidate.talk_model,
            candidate.talk_effort,
            candidate.coding_model,
            candidate.coding_effort,
        )
        compaction = normalize_compaction_settings(
            enabled=candidate.auto_compact_enabled,
            turn_threshold=candidate.auto_compact_turn_threshold,
            idle_minutes=candidate.auto_compact_idle_minutes,
            target_ratio=candidate.auto_compact_target_ratio,
            recent_turns_to_keep=candidate.auto_compact_recent_turns,
        )
        normalized = replace(
            candidate,
            talk_model=talk_model,
            talk_effort=talk_effort,
            coding_model=coding_model,
            coding_effort=coding_effort,
            auto_compact_enabled=compaction.enabled,
            auto_compact_turn_threshold=compaction.turn_threshold,
            auto_compact_idle_minutes=compaction.idle_minutes,
            auto_compact_target_ratio=compaction.target_ratio,
            auto_compact_recent_turns=compaction.recent_turns_to_keep,
        )
        _write_settings_locked(settings_path, normalized)
        return normalized
