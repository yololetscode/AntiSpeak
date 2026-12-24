"""Official Antigravity bridge using agentapi, hooks, and transcript.jsonl watching."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
import re
import shutil
import threading
from typing import Final

from server.config import ANTIGRAVITY_BRAIN_DIR, VOICE_SYSTEM_HINT

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.bridge")
UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TRANSCRIPT_POLL_SECONDS: Final[float] = 0.25

ReplyCallback = Callable[[str, str], Awaitable[None]]


def find_agentapi_binary() -> str | None:
    """Locate the official agentapi CLI on PATH or standard Antigravity locations."""
    found = shutil.which("agentapi")
    if found:
        return found
    fallback = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
    return str(fallback) if fallback.exists() else None


def _extract_error_detail(stdout: str, stderr: str) -> str:
    """Extract a human-readable error message from agentapi stderr or JSON stdout."""
    err_text = stderr.strip()
    if err_text:
        return err_text
    out_text = stdout.strip()
    if not out_text:
        return ""
    try:
        parsed = json.loads(out_text)
    except json.JSONDecodeError:
        return out_text
    if isinstance(parsed, dict) and parsed.get("error"):
        return str(parsed["error"]).strip()
    return out_text


def _build_send_args(conv_id: str, text: str, as_user: bool) -> list[str]:
    """Build agentapi send-message arguments with or without --as-user."""
    if as_user:
        return ["send-message", "--as-user", conv_id, text]
    return ["send-message", "--title=AntiSpeak Voice", conv_id, text]


class AntigravityBridge:
    """Connects voice turns to an Antigravity conversation and deduplicates replies."""

    def __init__(self, brain_dir: Path = ANTIGRAVITY_BRAIN_DIR) -> None:
        self._brain_dir = brain_dir
        self._agentapi = find_agentapi_binary()
        self._conversation_id: str | None = None
        self._allow_as_user: bool = True
        self._seen_steps: set[tuple[str, int]] = set()
        self._lock = threading.Lock()
        self._watcher_task: asyncio.Task[None] | None = None
        self._reply_callback: ReplyCallback | None = None

    @property
    def conversation_id(self) -> str | None:
        """Currently linked Antigravity conversation ID, if any."""
        return self._conversation_id

    @property
    def mode(self) -> str:
        """Return 'agentapi' when agentapi is reachable, else 'standalone'."""
        return "agentapi" if self._agentapi else "standalone"

    def set_reply_callback(self, callback: ReplyCallback) -> None:
        """Register the async coroutine invoked when a new assistant reply arrives."""
        self._reply_callback = callback

    def attach_conversation(self, conversation_id: str) -> None:
        """Attach the voice bridge to an existing Antigravity conversation."""
        with self._lock:
            self._conversation_id = conversation_id.strip()
        LOGGER.info("Attached to Antigravity conversation %s", conversation_id[:8])

    def start_watcher(self) -> None:
        """Start the fallback transcript.jsonl polling loop."""
        if self._watcher_task is None or self._watcher_task.done():
            self._watcher_task = asyncio.create_task(self._watch_loop())

    async def stop_watcher(self) -> None:
        """Cancel and await the transcript polling task."""
        if not self._watcher_task:
            return
        self._watcher_task.cancel()
        try:
            await self._watcher_task
        except asyncio.CancelledError:
            pass

    async def send_user_utterance(self, text: str) -> dict[str, str]:
        """Forward a transcribed utterance to Antigravity via agentapi."""
        cleaned = text.strip()
        if not cleaned:
            return {"status": "empty"}
        if not self._agentapi:
            return {"status": "standalone", "message": "agentapi unavailable"}

        conv_id = self._conversation_id
        if not conv_id:
            return await self._create_conversation(cleaned)
        return await self._send_message(conv_id, cleaned)

    async def _create_conversation(self, text: str) -> dict[str, str]:
        """Start a new Antigravity conversation seeded with the voice hint."""
        prompt = f"{VOICE_SYSTEM_HINT}\n\n{text}"
        code, stdout, stderr = await self._run_agentapi(
            ["new-conversation", "--title=AntiSpeak Voice", prompt]
        )
        if code != 0:
            detail = _extract_error_detail(stdout, stderr)
            LOGGER.warning("agentapi new-conversation failed (rc=%d): %s", code, detail[:240])
            return {"status": "error", "message": detail or "new-conversation failed"}
        match = UUID_RE.search(stdout)
        if match:
            self.attach_conversation(match.group(0))
        return {"status": "sent", "conversationId": self._conversation_id or ""}

    async def _send_message(self, conv_id: str, text: str) -> dict[str, str]:
        """Append a spoken turn to the linked Antigravity conversation."""
        as_user = self._allow_as_user
        code, stdout, stderr = await self._run_agentapi(_build_send_args(conv_id, text, as_user))
        detail = _extract_error_detail(stdout, stderr) if code != 0 else ""
        if code != 0 and as_user and "--as-user" in detail:
            self._allow_as_user = False
            LOGGER.info("agentapi --as-user unavailable outside sidecar; retrying with title")
            code, stdout, stderr = await self._run_agentapi(
                _build_send_args(conv_id, text, False)
            )
            detail = _extract_error_detail(stdout, stderr) if code != 0 else ""
        if code != 0:
            LOGGER.warning("agentapi send-message failed (rc=%d): %s", code, detail[:240])
            return {"status": "error", "message": detail or "send-message failed"}
        return {"status": "sent", "conversationId": conv_id}

    async def _run_agentapi(self, args: list[str]) -> tuple[int, str, str]:
        """Run the agentapi subprocess with bounded timeout."""
        assert self._agentapi is not None
        try:
            proc = await asyncio.create_subprocess_exec(
                self._agentapi,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            return (
                int(proc.returncode or 0),
                stdout_b.decode("utf-8", errors="replace"),
                stderr_b.decode("utf-8", errors="replace"),
            )
        except Exception as exc:
            return 1, "", str(exc)

    def _mark_seen(self, conv_id: str, step_index: int) -> bool:
        """Record (conv_id, step_index); return True only on first sighting."""
        key = (conv_id, step_index)
        with self._lock:
            if key in self._seen_steps:
                return False
            self._seen_steps.add(key)
            return True

    async def ingest_reply(self, conv_id: str, step_index: int, content: str) -> bool:
        """Deliver an assistant reply if it has not been spoken yet."""
        text = content.strip()
        if not text:
            return False
        if not self._conversation_id or conv_id != self._conversation_id:
            return False
        if not self._mark_seen(conv_id, step_index):
            return False
        if self._reply_callback is None:
            return False
        await self._reply_callback(conv_id, text)
        return True

    def _read_latest_reply(self, conv_id: str) -> tuple[int, str] | None:
        """Read the newest completed PLANNER_RESPONSE content from transcript.jsonl."""
        path = self._brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if not path.exists():
            return None
        latest: tuple[int, str] | None = None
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
                latest = (int(obj.get("step_index", -1)), content)
                break
        return latest

    async def _watch_loop(self) -> None:
        """Poll the linked conversation transcript as a backup to lifecycle hooks."""
        while True:
            await asyncio.sleep(TRANSCRIPT_POLL_SECONDS)
            conv_id = self._conversation_id
            if not conv_id:
                continue
            latest = self._read_latest_reply(conv_id)
            if latest is None:
                continue
            step_index, content = latest
            await self.ingest_reply(conv_id, step_index, content)


def _parse_json_line(line: str) -> dict | None:
    """Safely parse one JSONL line into a dict or return None."""
    if not line.strip():
        return None
    try:
        parsed = json.loads(line)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None
