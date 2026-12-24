"""Metadata and SHA-256 caching helpers for LAN OTA Android APK updates."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Final

from server.config import APP_VERSION

HASH_CHUNK_BYTES: Final[int] = 65536
_DIGEST_CACHE: dict[tuple[str, int, int], str] = {}


def _compute_sha256_cached(apk_path: Path, mtime_ns: int, size_bytes: int) -> str:
    """Compute and cache the lowercase hex SHA-256 digest of the APK file."""
    cache_key = (str(apk_path.resolve()), mtime_ns, size_bytes)
    cached = _DIGEST_CACHE.get(cache_key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with apk_path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    hex_digest = digest.hexdigest()
    # Keep cache bounded to the newest stat signature for this path.
    _DIGEST_CACHE.clear()
    _DIGEST_CACHE[cache_key] = hex_digest
    return hex_digest


def _read_manifest_versions(manifest_path: Path) -> tuple[int, str]:
    """Read versionCode and versionName from apk_manifest.json with safe defaults."""
    if not manifest_path.is_file():
        return 1, APP_VERSION
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 1, APP_VERSION
    if not isinstance(parsed, dict):
        return 1, APP_VERSION
    raw_code = parsed.get("versionCode", 1)
    version_code = raw_code if isinstance(raw_code, int) and raw_code > 0 else 1
    raw_name = str(parsed.get("versionName") or APP_VERSION).strip()
    return version_code, raw_name or APP_VERSION


def get_apk_metadata(apk_path: Path, manifest_path: Path) -> dict[str, Any]:
    """Return LAN OTA update metadata for the built AntiSpeak APK, if present."""
    if not apk_path.is_file():
        return {"available": False}
    try:
        stat = apk_path.stat()
        sha256 = _compute_sha256_cached(apk_path, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {"available": False}
    version_code, version_name = _read_manifest_versions(manifest_path)
    return {
        "available": True,
        "versionCode": version_code,
        "versionName": version_name,
        "sha256": sha256,
        "sizeBytes": stat.st_size,
        "updatedAt": round(stat.st_mtime, 2),
    }
