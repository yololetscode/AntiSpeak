"""Persistent runtime preferences (e.g., GPU acceleration toggle) with 0600 permissions."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
from typing import Final

from server.config import SECRET_FILE_MODE

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.runtime_settings")
DEFAULT_GPU_ACCELERATION: Final[bool] = True


@dataclass(frozen=True)
class RuntimeSettings:
    """Immutable runtime toggles persisted between server restarts."""

    gpu_acceleration: bool = DEFAULT_GPU_ACCELERATION


def load_runtime_settings(settings_path: Path | None) -> RuntimeSettings:
    """Load persisted runtime settings, falling back safely to defaults."""
    if settings_path is None or not settings_path.is_file():
        return RuntimeSettings()
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return RuntimeSettings()
        gpu_enabled = raw.get("gpuAcceleration", DEFAULT_GPU_ACCELERATION)
        return RuntimeSettings(gpu_acceleration=bool(gpu_enabled))
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        LOGGER.warning("Ignoring invalid runtime settings %s: %s", settings_path, exc)
        return RuntimeSettings()


def save_runtime_settings(settings_path: Path, settings: RuntimeSettings) -> None:
    """Atomically write runtime settings JSON with owner-only permissions."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"gpuAcceleration": settings.gpu_acceleration}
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
