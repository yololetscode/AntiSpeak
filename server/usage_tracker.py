"""Session token estimation and official Antigravity CLI (agy) quota readout."""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import shutil
import subprocess
import threading
import time
from typing import Any, Final

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.usage")

# Deterministic token estimation and quota probe caching bounds
ESTIMATED_CHARS_PER_TOKEN: Final[float] = 4.0
QUOTA_CACHE_TTL_SECONDS: Final[float] = 60.0
QUOTA_CMD_TIMEOUT_SECONDS: Final[float] = 5.0
MAX_SANITIZED_REASON_CHARS: Final[int] = 160

AgyCommandRunner = Callable[[str], tuple[int, str, str]]


def estimate_tokens(char_count: int) -> int:
    """Estimate LLM token count from character length using a ~4 chars/token heuristic."""
    if char_count <= 0:
        return 0
    return max(1, int(round(char_count / ESTIMATED_CHARS_PER_TOKEN)))


def _sanitize_reason(raw: str, fallback: str) -> str:
    """Collapse whitespace and truncate error details so sensitive output cannot leak."""
    cleaned = " ".join((raw or "").split()).strip()
    if not cleaned:
        return fallback
    return cleaned[:MAX_SANITIZED_REASON_CHARS]


def _extract_groups_list(parsed: Any) -> list[Any]:
    """Locate quota group entries inside an official agy usage JSON payload."""
    if not isinstance(parsed, dict):
        return []
    command_obj = parsed.get("command")
    if isinstance(command_obj, dict):
        data_obj = command_obj.get("data")
        if isinstance(data_obj, dict) and isinstance(data_obj.get("groups"), list):
            return data_obj["groups"]
    data_obj = parsed.get("data")
    if isinstance(data_obj, dict) and isinstance(data_obj.get("groups"), list):
        return data_obj["groups"]
    groups = parsed.get("groups")
    return groups if isinstance(groups, list) else []


def _parse_bucket_entry(entry: dict[str, Any], group_label: str) -> dict[str, Any] | None:
    """Parse one quota bucket dict into a normalized non-sensitive telemetry record."""
    raw_frac = entry.get("remaining_fraction", entry.get("remainingFraction"))
    if raw_frac is None or isinstance(raw_frac, bool):
        return None
    try:
        fraction = max(0.0, min(1.0, float(raw_frac)))
    except (TypeError, ValueError):
        return None
    bucket_id = str(entry.get("id") or entry.get("model_id") or entry.get("name") or "quota").strip()
    label = str(entry.get("label") or entry.get("name") or group_label or bucket_id).strip()
    reset_time = str(entry.get("reset_time") or entry.get("resetTime") or "").strip() or None
    return {
        "id": bucket_id,
        "label": label,
        "remainingFraction": round(fraction, 4),
        "remainingPercent": int(round(fraction * 100.0)),
        "resetTime": reset_time,
    }


def _collect_buckets_from_group(group: Any) -> list[dict[str, Any]]:
    """Extract normalized quota buckets from one group object."""
    if not isinstance(group, dict):
        return []
    group_label = str(group.get("label") or group.get("name") or group.get("id") or "").strip()
    raw_buckets = group.get("buckets")
    if not isinstance(raw_buckets, list):
        direct = _parse_bucket_entry(group, group_label)
        return [direct] if direct is not None else []
    buckets: list[dict[str, Any]] = []
    for raw in raw_buckets:
        if not isinstance(raw, dict):
            continue
        parsed = _parse_bucket_entry(raw, group_label)
        if parsed is not None:
            buckets.append(parsed)
    return buckets


def parse_agy_usage_json(raw_stdout: str, checked_at: float) -> dict[str, Any]:
    """Parse official `agy usage --json` stdout into a normalized quota readout."""
    try:
        parsed = json.loads(raw_stdout)
    except (TypeError, ValueError, json.JSONDecodeError):
        return _build_unavailable_quota(
            source="agy_cli",
            reason="Antigravity CLI returned unreadable usage output.",
            checked_at=checked_at,
        )

    buckets: list[dict[str, Any]] = []
    for group in _extract_groups_list(parsed):
        buckets.extend(_collect_buckets_from_group(group))
    if not buckets and isinstance(parsed, dict) and isinstance(parsed.get("buckets"), list):
        buckets.extend(_collect_buckets_from_group(parsed))

    if not buckets:
        return _build_unavailable_quota(
            source="agy_cli",
            reason="No quota buckets reported by Antigravity CLI.",
            checked_at=checked_at,
        )

    lowest = min(item["remainingPercent"] for item in buckets)
    summary_parts = [f"{item['label']}: {item['remainingPercent']}%" for item in buckets[:3]]
    return {
        "available": True,
        "source": "agy_cli",
        "reason": None,
        "summary": " · ".join(summary_parts),
        "lowestRemainingPercent": lowest,
        "buckets": buckets,
        "checkedAt": round(checked_at, 1),
    }


def _build_unavailable_quota(source: str, reason: str, checked_at: float) -> dict[str, Any]:
    """Build an explicit unavailable quota snapshot without treating errors as healthy."""
    return {
        "available": False,
        "source": source,
        "reason": reason,
        "summary": None,
        "lowestRemainingPercent": None,
        "buckets": [],
        "checkedAt": round(checked_at, 1),
    }


def _default_run_agy_usage(binary_path: str) -> tuple[int, str, str]:
    """Invoke the official `agy usage --json` CLI with a bounded timeout."""
    try:
        proc = subprocess.run(
            [binary_path, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=QUOTA_CMD_TIMEOUT_SECONDS,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "Timed out querying Antigravity CLI usage."
    except OSError as exc:
        return 1, "", f"Unable to run Antigravity CLI ({exc.__class__.__name__})."


class AntigravityQuotaProbe:
    """Cached reader for official Antigravity CLI (`agy usage --json`) quota status."""

    def __init__(
        self,
        binary_finder: Callable[[], str | None] | None = None,
        command_runner: AgyCommandRunner | None = None,
        cache_ttl_s: float = QUOTA_CACHE_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._find_binary = binary_finder or (lambda: shutil.which("agy"))
        self._run_command = command_runner or _default_run_agy_usage
        self._cache_ttl_s = max(1.0, float(cache_ttl_s))
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._cached_at: float = 0.0

    def _is_cache_fresh_locked(self, now: float) -> bool:
        """Return True when a cached quota result is still within its TTL window."""
        return self._cached is not None and (now - self._cached_at) < self._cache_ttl_s

    def get_cached_snapshot(self) -> dict[str, Any]:
        """Return the latest cached quota state without blocking on a CLI subprocess."""
        now = self._clock()
        with self._lock:
            if self._cached is not None:
                return dict(self._cached)
        if self._find_binary() is None:
            return self.refresh_sync(force=False)
        return _build_unavailable_quota(
            source="agy_cli",
            reason="Quota refresh pending.",
            checked_at=now,
        )

    def refresh_sync(self, force: bool = False) -> dict[str, Any]:
        """Query `agy usage --json` when installed and cache is stale or forced."""
        now = self._clock()
        with self._lock:
            if not force and self._is_cache_fresh_locked(now):
                return dict(self._cached or {})

        binary = self._find_binary()
        if not binary:
            result = _build_unavailable_quota(
                source="unavailable",
                reason="Antigravity CLI (agy) not installed; official quota readout unavailable.",
                checked_at=now,
            )
            return self._store_cache(result, now)

        rc, stdout, stderr = self._run_command(binary)
        if rc != 0:
            detail = _sanitize_reason(
                stderr or stdout,
                "Antigravity CLI usage check failed (sign in via agy login).",
            )
            LOGGER.debug("Official agy usage check returned rc=%d: %s", rc, detail)
            result = _build_unavailable_quota(source="agy_cli", reason=detail, checked_at=now)
            return self._store_cache(result, now)

        result = parse_agy_usage_json(stdout, checked_at=now)
        return self._store_cache(result, now)

    def _store_cache(self, snapshot: dict[str, Any], timestamp: float) -> dict[str, Any]:
        """Save a freshly computed quota snapshot under lock and return a copy."""
        with self._lock:
            self._cached = dict(snapshot)
            self._cached_at = timestamp
            return dict(snapshot)
