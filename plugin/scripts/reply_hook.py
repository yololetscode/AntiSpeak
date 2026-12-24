#!/usr/bin/env python3
"""Antigravity Stop/PostInvocation hook forwarding assistant replies to AntiSpeak.

Contract:
  - Always prints '{}' on stdout.
  - Never writes to stderr.
  - Always exits 0.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Final
import urllib.request

CONTROL_REPLY_URL: Final[str] = "http://127.0.0.1:8766/internal/reply"
HOOK_TOKEN_PATH: Final[Path] = Path("/home/james/Documents/AppProjects/AntiSpeak/var/hook.token")
REQUEST_TIMEOUT_SECONDS: Final[float] = 0.4


def _read_stdin_payload() -> dict:
    """Parse JSON hook payload from stdin without raising."""
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_latest_reply(transcript_path: str) -> tuple[int, str] | None:
    """Return (step_index, content) for the newest completed PLANNER_RESPONSE."""
    if not transcript_path:
        return None
    path = Path(transcript_path).expanduser()
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines[-40:]):
        obj = _parse_json_line(line)
        if obj is None or obj.get("type") != "PLANNER_RESPONSE":
            continue
        if obj.get("status") != "DONE" or obj.get("tool_calls"):
            continue
        content = str(obj.get("content") or "").strip()
        if content:
            return int(obj.get("step_index", -1)), content
    return None


def _parse_json_line(line: str) -> dict | None:
    """Parse one JSONL line safely."""
    if not line.strip():
        return None
    try:
        parsed = json.loads(line)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _post_reply(conv_id: str, step_index: int, content: str) -> None:
    """Forward the reply to the loopback AntiSpeak control server."""
    if not HOOK_TOKEN_PATH.exists():
        return
    token = HOOK_TOKEN_PATH.read_text(encoding="utf-8").strip()
    if not token:
        return
    body = json.dumps(
        {"conversationId": conv_id, "stepIndex": step_index, "content": content}
    ).encode("utf-8")
    req = urllib.request.Request(
        CONTROL_REPLY_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-AntiSpeak-Hook-Token": token,
        },
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS):
        pass


def main() -> int:
    """Read hook payload, forward latest assistant reply if present, and exit cleanly."""
    try:
        payload = _read_stdin_payload()
        conv_id = str(payload.get("conversationId") or "").strip()
        transcript_path = str(payload.get("transcriptPath") or "").strip()
        reply = _parse_latest_reply(transcript_path)
        if conv_id and reply is not None:
            step_index, content = reply
            _post_reply(conv_id, step_index, content)
    except Exception:
        pass
    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
