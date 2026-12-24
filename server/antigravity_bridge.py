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
from typing import Any, Final

from server.antigravity_models import (
    DEFAULT_CODING_EFFORT_ID,
    DEFAULT_CODING_MODEL_ID,
    DEFAULT_TALK_EFFORT_ID,
    DEFAULT_TALK_MODEL_ID,
    build_antigravity_settings_payload,
    normalize_antigravity_selection,
    resolve_coding_subagent_model,
    resolve_talk_model_flag,
)
from server.config import ANTIGRAVITY_BRAIN_DIR, ETA_REQUEST_PROMPT, VOICE_SYSTEM_HINT
from server.context_compactor import ActivityGuardResult, inspect_transcript_activity
from server.runtime_settings import load_runtime_settings, update_runtime_settings

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.bridge")
UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TRANSCRIPT_POLL_SECONDS: Final[float] = 0.25
_UNSET_CODING_OVERRIDE: Final[object] = object()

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


def _build_new_conversation_args(prompt: str, model_flag: str | None = None) -> list[str]:
    """Build agentapi new-conversation arguments with optional --model override."""
    args = ["new-conversation", "--title=AntiSpeak Voice"]
    if model_flag:
        args.append(f"--model={model_flag}")
    args.append(prompt)
    return args


def _build_send_args(
    conv_id: str,
    text: str,
    as_user: bool,
    model_flag: str | None = None,
) -> list[str]:
    """Build agentapi send-message arguments with optional --as-user and --model."""
    if not as_user:
        return ["send-message", "--title=AntiSpeak Voice", conv_id, text]
    args = ["send-message", "--as-user"]
    if model_flag:
        args.append(f"--model={model_flag}")
    args.extend([conv_id, text])
    return args


def _build_coding_hint(coding_subagent_model: str | None) -> str:
    """Build a concise directive telling the talk model which subagent model handles coding."""
    if coding_subagent_model:
        return (
            "[AntiSpeak coding delegation setting: When the user asks for project coding, "
            "debugging, refactoring, or implementation work, delegate it using invoke_subagent "
            f'with TypeName="self" and Model="{coding_subagent_model}".]'
        )
    return (
        "[AntiSpeak coding delegation setting: Coding delegation override cleared; "
        "use your default judgment for coding tasks.]"
    )


class AntigravityBridge:
    """Connects voice turns to an Antigravity conversation and deduplicates replies."""

    def __init__(
        self,
        brain_dir: Path = ANTIGRAVITY_BRAIN_DIR,
        settings_path: Path | None = None,
    ) -> None:
        self._brain_dir = brain_dir
        self._settings_path = settings_path
        self._agentapi = find_agentapi_binary()
        self._conversation_id: str | None = None
        self._allow_as_user: bool = True
        self._seen_steps: set[tuple[str, int]] = set()
        self._announced_coding_by_conv: dict[str, str | None] = {}
        self._pending_handoff_context: str | None = None
        self._rollover_count: int = 0
        self._lock = threading.Lock()
        self._watcher_task: asyncio.Task[None] | None = None
        self._reply_callback: ReplyCallback | None = None
        if settings_path is not None:
            persisted = load_runtime_settings(settings_path)
            self._talk_model = persisted.talk_model
            self._talk_effort = persisted.talk_effort
            self._coding_model = persisted.coding_model
            self._coding_effort = persisted.coding_effort
        else:
            self._talk_model = DEFAULT_TALK_MODEL_ID
            self._talk_effort = DEFAULT_TALK_EFFORT_ID
            self._coding_model = DEFAULT_CODING_MODEL_ID
            self._coding_effort = DEFAULT_CODING_EFFORT_ID

    @property
    def conversation_id(self) -> str | None:
        """Currently linked Antigravity conversation ID, if any."""
        return self._conversation_id

    @property
    def mode(self) -> str:
        """Return 'agentapi' when agentapi is reachable, else 'standalone'."""
        return "agentapi" if self._agentapi else "standalone"

    @property
    def has_pending_handoff(self) -> bool:
        """True when a compacted voice context is staged for the next user turn."""
        with self._lock:
            return self._pending_handoff_context is not None

    @property
    def rollover_count(self) -> int:
        """Total successful compacted conversation rollovers performed by this bridge."""
        with self._lock:
            return self._rollover_count

    def stage_compacted_handoff(self, handoff_context: str) -> None:
        """Stage a compacted context summary + recent turns for the next voice turn."""
        cleaned = handoff_context.strip()
        with self._lock:
            self._pending_handoff_context = cleaned or None

    def clear_compacted_handoff(self) -> None:
        """Discard any staged compacted context handoff."""
        with self._lock:
            self._pending_handoff_context = None

    def _peek_pending_handoff(self) -> str | None:
        """Read the staged compacted context handoff safely."""
        with self._lock:
            return self._pending_handoff_context

    def _transcript_path(self, conv_id: str) -> Path:
        """Build the official Antigravity transcript.jsonl path for a conversation."""
        return self._brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"

    def detect_active_project_work(self, now: float | None = None) -> ActivityGuardResult:
        """Inspect the linked conversation transcript for active projects, tools, or subagents."""
        conv_id = self._conversation_id
        if not conv_id:
            return ActivityGuardResult(busy=False, reason="idle")
        return inspect_transcript_activity(
            self._transcript_path(conv_id),
            brain_dir=self._brain_dir,
            now=now,
        )

    def set_reply_callback(self, callback: ReplyCallback) -> None:
        """Register the async coroutine invoked when a new assistant reply arrives."""
        self._reply_callback = callback

    def get_model_settings(self) -> dict[str, Any]:
        """Return active talk/coding model selections and full option catalogs."""
        with self._lock:
            return build_antigravity_settings_payload(
                self._talk_model,
                self._talk_effort,
                self._coding_model,
                self._coding_effort,
            )

    def update_model_settings(
        self,
        talk_model: str | None = None,
        talk_effort: str | None = None,
        coding_model: str | None = None,
        coding_effort: str | None = None,
    ) -> dict[str, Any]:
        """Validate, persist, and apply updated Antigravity talk and coding models."""
        with self._lock:
            next_talk, next_talk_effort, next_coding, next_coding_effort = (
                normalize_antigravity_selection(
                    talk_model if talk_model is not None else self._talk_model,
                    talk_effort if talk_effort is not None else self._talk_effort,
                    coding_model if coding_model is not None else self._coding_model,
                    coding_effort if coding_effort is not None else self._coding_effort,
                )
            )
            self._talk_model = next_talk
            self._talk_effort = next_talk_effort
            self._coding_model = next_coding
            self._coding_effort = next_coding_effort
            if self._settings_path is not None:
                update_runtime_settings(
                    self._settings_path,
                    talk_model=next_talk,
                    talk_effort=next_talk_effort,
                    coding_model=next_coding,
                    coding_effort=next_coding_effort,
                )
            return build_antigravity_settings_payload(
                self._talk_model,
                self._talk_effort,
                self._coding_model,
                self._coding_effort,
            )

    def _get_resolved_models(self) -> tuple[str | None, str | None]:
        """Snapshot resolved (talk_model_flag, coding_subagent_model) atomically."""
        with self._lock:
            return (
                resolve_talk_model_flag(self._talk_model, self._talk_effort),
                resolve_coding_subagent_model(self._coding_model, self._coding_effort),
            )

    def _prepare_turn_payload(
        self,
        conv_id: str,
        text: str,
        coding_subagent: str | None,
    ) -> tuple[str, bool]:
        """Prepend coding delegation hint only on first use or when setting changes."""
        with self._lock:
            previous = self._announced_coding_by_conv.get(conv_id, _UNSET_CODING_OVERRIDE)
        if previous is _UNSET_CODING_OVERRIDE and coding_subagent is None:
            return text, True
        if previous is not _UNSET_CODING_OVERRIDE and previous == coding_subagent:
            return text, False
        return f"{_build_coding_hint(coding_subagent)}\n\n{text}", True

    def _record_coding_announced(self, conv_id: str, coding_subagent: str | None) -> None:
        """Record that the conversation has received the current coding delegation rule."""
        with self._lock:
            self._announced_coding_by_conv[conv_id] = coding_subagent

    def attach_conversation(self, conversation_id: str) -> None:
        """Attach the voice bridge to an existing Antigravity conversation."""
        cleaned = conversation_id.strip()
        with self._lock:
            if self._conversation_id and self._conversation_id != cleaned:
                self._pending_handoff_context = None
            self._conversation_id = cleaned
        LOGGER.info("Attached to Antigravity conversation %s", cleaned[:8])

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
        handoff = self._peek_pending_handoff()
        if handoff:
            rollover = await self._try_compacted_rollover(cleaned, handoff)
            if rollover is not None:
                return rollover
        return await self._send_message(conv_id, cleaned)

    async def _try_compacted_rollover(
        self,
        text: str,
        handoff_context: str,
    ) -> dict[str, str] | None:
        """Roll over to a fresh voice chat seeded with compacted memory unless busy."""
        guard = self.detect_active_project_work()
        if guard.busy:
            LOGGER.info("Deferring compacted rollover while project is active (%s)", guard.reason)
            self.clear_compacted_handoff()
            return None
        result = await self._create_conversation(text, compacted_context=handoff_context)
        if result.get("status") != "sent":
            LOGGER.warning("Compacted rollover failed; falling back to active conversation")
            return None
        with self._lock:
            self._pending_handoff_context = None
            self._rollover_count += 1
        result["compactedRollover"] = "true"
        return result

    async def request_time_estimate(self) -> bool:
        """Ask the active Antigravity agent for a brief ETA check-in during long tasks."""
        if not self._agentapi or not self._conversation_id:
            return False
        result = await self._send_message(
            self._conversation_id, ETA_REQUEST_PROMPT, include_coding_hint=False
        )
        return result.get("status") == "sent"

    async def _create_conversation(
        self,
        text: str,
        compacted_context: str | None = None,
    ) -> dict[str, str]:
        """Start a new Antigravity conversation seeded with voice and optional compacted context."""
        talk_flag, coding_subagent = self._get_resolved_models()
        parts = [VOICE_SYSTEM_HINT]
        if coding_subagent:
            parts.append(_build_coding_hint(coding_subagent))
        if compacted_context:
            parts.append(compacted_context)
        parts.append(text)
        prompt = "\n\n".join(parts)
        code, stdout, stderr = await self._run_agentapi(
            _build_new_conversation_args(prompt, talk_flag)
        )
        if code != 0:
            detail = _extract_error_detail(stdout, stderr)
            LOGGER.warning("agentapi new-conversation failed (rc=%d): %s", code, detail[:240])
            return {"status": "error", "message": detail or "new-conversation failed"}
        match = UUID_RE.search(stdout)
        if match:
            new_conv_id = match.group(0)
            self.attach_conversation(new_conv_id)
            self._record_coding_announced(new_conv_id, coding_subagent)
        return {"status": "sent", "conversationId": self._conversation_id or ""}

    async def _send_message(
        self,
        conv_id: str,
        text: str,
        include_coding_hint: bool = True,
    ) -> dict[str, str]:
        """Append a spoken turn to the linked Antigravity conversation."""
        talk_flag, coding_subagent = self._get_resolved_models()
        payload_text = text
        should_record = False
        if include_coding_hint:
            payload_text, should_record = self._prepare_turn_payload(
                conv_id, text, coding_subagent
            )
        as_user = self._allow_as_user
        code, stdout, stderr = await self._run_agentapi(
            _build_send_args(conv_id, payload_text, as_user, talk_flag)
        )
        detail = _extract_error_detail(stdout, stderr) if code != 0 else ""
        if code != 0 and as_user and "--as-user" in detail:
            self._allow_as_user = False
            LOGGER.info("agentapi --as-user unavailable outside sidecar; retrying with title")
            code, stdout, stderr = await self._run_agentapi(
                _build_send_args(conv_id, payload_text, False, None)
            )
            detail = _extract_error_detail(stdout, stderr) if code != 0 else ""
        if code != 0:
            LOGGER.warning("agentapi send-message failed (rc=%d): %s", code, detail[:240])
            return {"status": "error", "message": detail or "send-message failed"}
        if should_record:
            self._record_coding_announced(conv_id, coding_subagent)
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
        path = self._transcript_path(conv_id)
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
