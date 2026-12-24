"""Native voice-side context auto-compactor with project-activity safety guards."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Final

from server.usage_tracker import estimate_tokens

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.compactor")

# Default auto-compaction settings and safe configuration bounds
DEFAULT_COMPACT_ENABLED: Final[bool] = True
DEFAULT_COMPACT_TURN_THRESHOLD: Final[int] = 25
MIN_COMPACT_TURN_THRESHOLD: Final[int] = 6
MAX_COMPACT_TURN_THRESHOLD: Final[int] = 200

DEFAULT_COMPACT_IDLE_MINUTES: Final[float] = 12.0
MIN_COMPACT_IDLE_MINUTES: Final[float] = 1.0
MAX_COMPACT_IDLE_MINUTES: Final[float] = 120.0

DEFAULT_COMPACT_TARGET_RATIO: Final[float] = 0.50
MIN_COMPACT_TARGET_RATIO: Final[float] = 0.25
MAX_COMPACT_TARGET_RATIO: Final[float] = 0.80

DEFAULT_RECENT_TURNS_KEEP: Final[int] = 8
MIN_RECENT_TURNS_KEEP: Final[int] = 4
MAX_RECENT_TURNS_KEEP: Final[int] = 20

# Summarization budget and background polling constants
MIN_OLDER_TURNS_TO_COMPACT: Final[int] = 2
MIN_SUMMARY_CHARS: Final[int] = 280
MAX_SUMMARY_CHARS: Final[int] = 4000
MAX_BULLET_CHARS: Final[int] = 120
OLDER_COMPRESSION_CAP_RATIO: Final[float] = 0.55
DEDUP_JACCARD_THRESHOLD: Final[float] = 0.65
IDLE_CHECK_INTERVAL_SECONDS: Final[float] = 15.0

# Transcript safety-guard inspection windows
TRANSCRIPT_INSPECT_TAIL_LINES: Final[int] = 120
PROJECT_TOOL_COOLDOWN_SECONDS: Final[float] = 60.0
ACTIVE_SUBAGENT_MAX_AGE_SECONDS: Final[float] = 3600.0
SUBAGENT_TRANSCRIPT_ACTIVE_SECONDS: Final[float] = 120.0
ACTIVE_TASK_MAX_AGE_SECONDS: Final[float] = 1800.0
RUNNING_STEP_STATUSES: Final[frozenset[str]] = frozenset(
    {"RUNNING", "PENDING", "IN_PROGRESS", "WAITING"}
)
PASSIVE_VOICE_MCP_TOOLS: Final[frozenset[str]] = frozenset(
    {"antispeak_status", "antispeak_attach"}
)

# Regex patterns for cleaning voice text and inspecting transcript lifecycle events
_HINT_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"\[(?:Voice session|AntiSpeak)[^\]]*\]", re.IGNORECASE
)
_LEAD_IN_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:yes|yeah|sure|okay|ok|agreed|great|alright)[,!\s]+|(?:good target|will do)[:,\s]+)",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"(?<=[.!?])\s+|\n+")
_WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9_./-]+", re.IGNORECASE)
_TECH_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+|\b[a-zA-Z0-9_-]+\.(?:py|kt|js|ts|json|md|sh|apk)\b|\b[a-z]+_[a-z0-9_]+\b|`[^`]+`)"
)
_SUBAGENT_CREATED_RE: Final[re.Pattern[str]] = re.compile(
    r'Created the following subagent:.*?"conversationId"\s*:\s*"([0-9a-fA-F-]{8,})"',
    re.DOTALL,
)
_SENDER_RE: Final[re.Pattern[str]] = re.compile(r"sender=([^\s\]]+)")
_TASK_ID_RE: Final[re.Pattern[str]] = re.compile(r"task id:\s*([^\s\n]+)", re.IGNORECASE)
_TASK_FINISHED_RE: Final[re.Pattern[str]] = re.compile(
    r'Task id\s+"([^"]+)"\s+(?:finished|cancelled|canceled|killed)', re.IGNORECASE
)

_FILLER_PHRASES: Final[frozenset[str]] = frozenset(
    {
        "ok",
        "okay",
        "thanks",
        "thank you",
        "got it",
        "sounds good",
        "makes sense",
        "anytime",
        "sure",
        "hello",
        "hi",
        "hey",
        "hey gemini",
        "good morning",
        "good afternoon",
        "good evening",
        "alright",
        "all right",
        "cool",
        "nice",
        "awesome",
        "great",
        "perfect",
        "yes",
        "yeah",
        "yep",
        "nope",
        "no problem",
        "you're welcome",
    }
)
_DECISION_KEYWORDS: Final[tuple[str, ...]] = (
    "prefer",
    "always",
    "never",
    "default",
    "threshold",
    "percent",
    "%",
    "minute",
    "turn",
    "model",
    "enable",
    "disable",
    "keep",
    "target",
    "switch",
    "must",
    "require",
    "avoid",
    "don't",
    "do not",
    "use ",
    "set ",
    "decided",
    "choose",
    "config",
    "setting",
)
_OPEN_KEYWORDS: Final[tuple[str, ...]] = (
    "next",
    "todo",
    "follow up",
    "pending",
    "waiting",
    "need to",
    "we should",
    "let's",
    "i'll",
    "will ",
    "later",
    "plan to",
    "question",
)
_STOP_WORDS: Final[frozenset[str]] = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "to",
        "of",
        "in",
        "on",
        "for",
        "with",
        "is",
        "are",
        "was",
        "be",
        "that",
        "this",
        "it",
        "we",
        "you",
        "i",
        "my",
        "your",
        "our",
    }
)


@dataclass(frozen=True)
class CompactionSettings:
    """Validated user-configurable settings for native voice context compaction."""

    enabled: bool = DEFAULT_COMPACT_ENABLED
    turn_threshold: int = DEFAULT_COMPACT_TURN_THRESHOLD
    idle_minutes: float = DEFAULT_COMPACT_IDLE_MINUTES
    target_ratio: float = DEFAULT_COMPACT_TARGET_RATIO
    recent_turns_to_keep: int = DEFAULT_RECENT_TURNS_KEEP


@dataclass(frozen=True)
class VoiceTurn:
    """Single user or assistant conversational turn tracked by AntiSpeak."""

    role: str
    text: str
    ts: float


@dataclass(frozen=True)
class ActivityGuardResult:
    """Safety-guard decision stating whether compaction must be suppressed."""

    busy: bool
    reason: str = "idle"


@dataclass(frozen=True)
class CompactionSnapshot:
    """Outcome and compression telemetry from one compaction attempt."""

    compacted: bool
    reason: str
    summary: str
    recent_turns: tuple[VoiceTurn, ...]
    chars_before: int
    chars_after: int
    compression_ratio: float
    turns_summarized: int
    recent_turns_kept: int
    compacted_at: float


@dataclass(frozen=True)
class _CandidateItem:
    """Scored candidate sentence extracted from older turns or prior memory."""

    category: str
    order_index: int
    score: float
    text: str
    tokens: frozenset[str]


ActivityGuardFn = Callable[[], ActivityGuardResult]


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    """Parse an integer safely and clamp it into [low, high]."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _clamp_float(value: Any, default: float, low: float, high: float, digits: int = 2) -> float:
    """Parse a float safely and clamp it into [low, high]."""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return round(max(low, min(high, parsed)), digits)


def normalize_compaction_settings(
    enabled: Any = DEFAULT_COMPACT_ENABLED,
    turn_threshold: Any = DEFAULT_COMPACT_TURN_THRESHOLD,
    idle_minutes: Any = DEFAULT_COMPACT_IDLE_MINUTES,
    target_ratio: Any = DEFAULT_COMPACT_TARGET_RATIO,
    recent_turns_to_keep: Any = DEFAULT_RECENT_TURNS_KEEP,
) -> CompactionSettings:
    """Validate and clamp all voice auto-compaction settings to safe bounds."""
    resolved_enabled = DEFAULT_COMPACT_ENABLED if enabled is None else bool(enabled)
    resolved_turns = _clamp_int(
        turn_threshold,
        DEFAULT_COMPACT_TURN_THRESHOLD,
        MIN_COMPACT_TURN_THRESHOLD,
        MAX_COMPACT_TURN_THRESHOLD,
    )
    resolved_idle = _clamp_float(
        idle_minutes,
        DEFAULT_COMPACT_IDLE_MINUTES,
        MIN_COMPACT_IDLE_MINUTES,
        MAX_COMPACT_IDLE_MINUTES,
        digits=1,
    )
    resolved_ratio = _clamp_float(
        target_ratio,
        DEFAULT_COMPACT_TARGET_RATIO,
        MIN_COMPACT_TARGET_RATIO,
        MAX_COMPACT_TARGET_RATIO,
        digits=2,
    )
    resolved_recent = _clamp_int(
        recent_turns_to_keep,
        DEFAULT_RECENT_TURNS_KEEP,
        MIN_RECENT_TURNS_KEEP,
        MAX_RECENT_TURNS_KEEP,
    )
    return CompactionSettings(
        enabled=resolved_enabled,
        turn_threshold=resolved_turns,
        idle_minutes=resolved_idle,
        target_ratio=resolved_ratio,
        recent_turns_to_keep=resolved_recent,
    )


def _format_role_label(role: str) -> str:
    """Format a turn role consistently for summaries and handoff prompts."""
    return "User" if role == "user" else "Assistant"


def _measure_turns_chars(turns: Sequence[VoiceTurn]) -> int:
    """Measure rendered character footprint of a list of turns."""
    return sum(len(_format_role_label(turn.role)) + 2 + len(turn.text) for turn in turns)


def _measure_context_chars(summary: str, turns: Sequence[VoiceTurn]) -> int:
    """Measure combined character footprint of running summary and buffered turns."""
    summary_chars = len(summary) + 2 if summary else 0
    return summary_chars + _measure_turns_chars(turns)


def _clean_voice_text(text: str) -> str:
    """Strip internal prompt tags and collapse redundant whitespace."""
    stripped = _HINT_BLOCK_RE.sub("", text or "")
    return _WHITESPACE_RE.sub(" ", stripped).strip()


def _is_low_signal_filler(sentence: str) -> bool:
    """Return True when a short phrase is conversational filler with no retained value."""
    normalized = re.sub(r"[^a-z0-9'\s]", "", sentence.lower()).strip()
    if not normalized:
        return True
    if normalized in _FILLER_PHRASES:
        return True
    words = normalized.split()
    return len(words) <= 2 and len(normalized) <= 14 and "?" not in sentence


def _content_tokens(text: str) -> frozenset[str]:
    """Extract normalized non-stopword tokens for duplicate detection."""
    raw = _WORD_RE.findall(text.lower())
    return frozenset(tok for tok in raw if len(tok) > 2 and tok not in _STOP_WORDS)


def _classify_sentence(sentence: str) -> str:
    """Categorize a sentence into decision, open thread, or general context."""
    lower = sentence.lower()
    if any(keyword in lower for keyword in _DECISION_KEYWORDS):
        return "decision"
    if sentence.endswith("?") or any(keyword in lower for keyword in _OPEN_KEYWORDS):
        return "open"
    return "context"


def _clip_sentence(text: str, max_chars: int = MAX_BULLET_CHARS) -> str:
    """Clip an overly long sentence cleanly at a word boundary."""
    if len(text) <= max_chars:
        return text
    clipped = text[: max(20, max_chars - 1)].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{clipped}…"


def _score_sentence(sentence: str, role: str, category: str, recency: float) -> float:
    """Score a candidate sentence by decision value, technical signal, and recency."""
    base_scores = {"decision": 2.6, "open": 1.9, "context": 1.1}
    score = base_scores.get(category, 1.0) + (1.0 * recency)
    if re.search(r"\d", sentence):
        score += 1.2
    if _TECH_TOKEN_RE.search(sentence):
        score += 1.2
    if role == "user":
        score += 0.9 if category == "decision" else 0.4
    if 28 <= len(sentence) <= 180:
        score += 0.5
    if re.search(r"\s[A-Z][a-zA-Z0-9]+", sentence):
        score += 0.3
    return score


def _format_summary_role(role: str) -> str:
    """Use compact role prefixes inside running memory to maximize retained facts."""
    return "User" if role == "user" else "AI"


def _condense_sentence(text: str) -> str:
    """Trim redundant conversational lead-ins while preserving facts, numbers, and names."""
    condensed = _LEAD_IN_RE.sub("", text).strip()
    return condensed or text.strip()


def _extract_prior_candidates(prior_summary: str) -> list[_CandidateItem]:
    """Parse existing bullet lines from a prior running summary for rolling re-compaction."""
    if not prior_summary.strip():
        return []
    items: list[_CandidateItem] = []
    current_category = "context"
    for idx, raw_line in enumerate(prior_summary.splitlines()):
        line = raw_line.strip()
        lower = line.lower()
        if lower.startswith("decisions"):
            current_category = "decision"
            continue
        if lower.startswith("open"):
            current_category = "open"
            continue
        if lower.startswith("context") or lower.startswith("key context"):
            current_category = "context"
            continue
        if not line.startswith("- "):
            continue
        bullet_body = line[2:].strip()
        if not bullet_body:
            continue
        score = _score_sentence(bullet_body, "user", current_category, recency=0.35)
        items.append(
            _CandidateItem(
                category=current_category,
                order_index=idx,
                score=score,
                text=_clip_sentence(bullet_body),
                tokens=_content_tokens(bullet_body),
            )
        )
    return items


def _extract_turn_candidates(older_turns: Sequence[VoiceTurn], offset: int) -> list[_CandidateItem]:
    """Extract and score high-signal sentences from older turns scheduled for compaction."""
    candidates: list[_CandidateItem] = []
    total = max(1, len(older_turns) - 1)
    order = offset
    for turn_idx, turn in enumerate(older_turns):
        cleaned = _clean_voice_text(turn.text)
        if not cleaned:
            continue
        recency = turn_idx / total if len(older_turns) > 1 else 1.0
        role_label = _format_summary_role(turn.role)
        for sentence in _SENTENCE_SPLIT_RE.split(cleaned):
            piece = _condense_sentence(sentence.strip())
            if not piece or _is_low_signal_filler(piece):
                continue
            category = _classify_sentence(piece)
            bullet = _clip_sentence(f"{role_label}: {piece}")
            score = _score_sentence(piece, turn.role, category, recency)
            candidates.append(
                _CandidateItem(
                    category=category,
                    order_index=order,
                    score=score,
                    text=bullet,
                    tokens=_content_tokens(piece),
                )
            )
            order += 1
    return candidates


def _is_near_duplicate(candidate: _CandidateItem, selected: Sequence[_CandidateItem]) -> bool:
    """Detect high lexical overlap so repeated statements do not waste summary budget."""
    if not candidate.tokens:
        return False
    for existing in selected:
        if not existing.tokens:
            continue
        overlap = len(candidate.tokens & existing.tokens)
        union = len(candidate.tokens | existing.tokens)
        if union > 0 and (overlap / union) >= DEDUP_JACCARD_THRESHOLD:
            return True
    return False


def _compute_summary_budget(
    chars_before: int,
    recent_chars: int,
    target_ratio: float,
) -> int:
    """Compute a summary character budget targeting overall ~50% compression safely."""
    older_chars = max(1, chars_before - recent_chars)
    older_cap = max(80, int(round(older_chars * OLDER_COMPRESSION_CAP_RATIO)))
    target_total = int(round(chars_before * target_ratio))
    desired = target_total - recent_chars
    if desired <= 0:
        # Recent verbatim turns already occupy >= target_ratio; still compress older turns ~50%.
        older_target = int(round(older_chars * target_ratio))
        return min(MAX_SUMMARY_CHARS, older_cap, max(80, older_target))
    return min(MAX_SUMMARY_CHARS, older_cap, max(MIN_SUMMARY_CHARS, desired))


def _render_summary(
    selected: Sequence[_CandidateItem],
    turns_summarized: int,
    recent_kept: int,
) -> str:
    """Format selected high-signal bullets into a compact structured running memory."""
    header = f"Memory ({turns_summarized} turns compacted, {recent_kept} verbatim):"
    sections = (
        ("decision", "Decisions:"),
        ("context", "Context:"),
        ("open", "Open:"),
    )
    lines = [header]
    for category, heading in sections:
        group = sorted(
            (item for item in selected if item.category == category),
            key=lambda entry: entry.order_index,
        )
        if not group:
            continue
        lines.append(heading)
        lines.extend(f"- {item.text}" for item in group)
    return "\n".join(lines)


def _select_within_budget(
    candidates: Sequence[_CandidateItem],
    budget: int,
    turns_summarized: int,
    recent_kept: int,
) -> str:
    """Greedily pick highest-signal unique items that fit within the character budget."""
    ranked = sorted(candidates, key=lambda item: (-item.score, item.order_index))
    selected: list[_CandidateItem] = []
    for candidate in ranked:
        if _is_near_duplicate(candidate, selected):
            continue
        trial = _render_summary([*selected, candidate], turns_summarized, recent_kept)
        if len(trial) <= budget:
            selected.append(candidate)
    if selected:
        return _render_summary(selected, turns_summarized, recent_kept)
    fallback = f"Memory ({turns_summarized} turns compacted, {recent_kept} verbatim): routine exchange."
    return _clip_sentence(fallback, max_chars=max(60, budget))


def compact_voice_context(
    turns: Sequence[VoiceTurn],
    prior_summary: str,
    settings: CompactionSettings,
    reason: str = "manual",
    now: float | None = None,
) -> CompactionSnapshot:
    """Compress older voice turns toward ~50% total size while keeping recent turns verbatim."""
    timestamp = time.time() if now is None else float(now)
    chars_before = _measure_context_chars(prior_summary, turns)
    keep_count = min(len(turns), max(1, settings.recent_turns_to_keep))
    older_count = len(turns) - keep_count
    if older_count < MIN_OLDER_TURNS_TO_COMPACT:
        return CompactionSnapshot(
            compacted=False,
            reason="too_few_turns",
            summary=prior_summary,
            recent_turns=tuple(turns),
            chars_before=chars_before,
            chars_after=chars_before,
            compression_ratio=1.0,
            turns_summarized=0,
            recent_turns_kept=len(turns),
            compacted_at=timestamp,
        )

    older_turns = tuple(turns[:-keep_count])
    recent_turns = tuple(turns[-keep_count:])
    recent_chars = _measure_turns_chars(recent_turns)
    budget = _compute_summary_budget(chars_before, recent_chars, settings.target_ratio)

    prior_items = _extract_prior_candidates(prior_summary)
    new_items = _extract_turn_candidates(older_turns, offset=len(prior_items) + 1)
    summary = _select_within_budget(
        [*prior_items, *new_items],
        budget=budget,
        turns_summarized=len(older_turns),
        recent_kept=len(recent_turns),
    )
    chars_after = _measure_context_chars(summary, recent_turns)
    ratio = round(chars_after / max(1, chars_before), 3)
    return CompactionSnapshot(
        compacted=True,
        reason=reason,
        summary=summary,
        recent_turns=recent_turns,
        chars_before=chars_before,
        chars_after=chars_after,
        compression_ratio=ratio,
        turns_summarized=len(older_turns),
        recent_turns_kept=len(recent_turns),
        compacted_at=timestamp,
    )


def build_handoff_context(summary: str, recent_turns: Sequence[VoiceTurn]) -> str:
    """Render the compacted running summary and verbatim recent turns for bridge rollover."""
    lines = [
        "[AntiSpeak Compacted Voice Context — earlier turns summarized; recent turns verbatim]",
    ]
    if summary.strip():
        lines.append(summary.strip())
    if recent_turns:
        lines.append("")
        lines.append("Recent turns (verbatim):")
        for turn in recent_turns:
            lines.append(f"{_format_role_label(turn.role)}: {turn.text}")
    lines.append(
        "[End Compacted Voice Context — continue the voice conversation seamlessly below]"
    )
    return "\n".join(lines)


def _parse_iso_epoch(raw_ts: Any) -> float | None:
    """Parse an ISO-8601 UTC timestamp string into Unix epoch seconds."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    normalized = raw_ts.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_transcript_entries(transcript_path: Path) -> list[dict[str, Any]]:
    """Read and parse the tail of an Antigravity transcript.jsonl file safely."""
    if not transcript_path.is_file():
        return []
    try:
        raw_lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw_lines[-TRANSCRIPT_INSPECT_TAIL_LINES:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def _is_project_tool_call(tool_call: dict[str, Any]) -> bool:
    """Return True when a PLANNER_RESPONSE tool call represents project or task work."""
    name = str(tool_call.get("name") or "").strip()
    if not name:
        return False
    if name != "call_mcp_tool":
        return True
    args = tool_call.get("args")
    tool_name = str(args.get("ToolName") or "").strip('" ') if isinstance(args, dict) else ""
    return tool_name not in PASSIVE_VOICE_MCP_TOOLS


def _check_tail_turn_activity(entries: Sequence[dict[str, Any]]) -> ActivityGuardResult | None:
    """Detect an in-flight turn, pending tool loop, or running step at the transcript tail."""
    last_prompt_step = -1
    last_tool_step = -1
    last_terminal_reply_step = -1
    for obj in entries:
        step_idx = int(obj.get("step_index", -1))
        entry_type = str(obj.get("type") or "")
        status = str(obj.get("status") or "")
        if entry_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
            last_prompt_step = max(last_prompt_step, step_idx)
            continue
        if entry_type != "PLANNER_RESPONSE":
            continue
        if obj.get("tool_calls"):
            last_tool_step = max(last_tool_step, step_idx)
        elif status == "DONE":
            last_terminal_reply_step = max(last_terminal_reply_step, step_idx)

    if last_tool_step > last_terminal_reply_step:
        return ActivityGuardResult(busy=True, reason="transcript_tool_loop_active")
    if last_prompt_step > last_terminal_reply_step:
        return ActivityGuardResult(busy=True, reason="transcript_turn_active")
    tail_status = str(entries[-1].get("status") or "")
    if tail_status in RUNNING_STEP_STATUSES:
        return ActivityGuardResult(busy=True, reason="transcript_step_running")
    return None


def _has_recent_subagent_log(brain_dir: Path | None, sub_id: str, now: float) -> bool:
    """Return True when a subagent's own transcript file was updated recently."""
    if brain_dir is None:
        return False
    sub_log = brain_dir / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not sub_log.is_file():
        return False
    try:
        return (now - sub_log.stat().st_mtime) <= SUBAGENT_TRANSCRIPT_ACTIVE_SECONDS
    except OSError:
        return False


def _is_subagent_still_active(
    sub_id: str,
    created_ts: float | None,
    brain_dir: Path | None,
    now: float,
) -> bool:
    """Return True if an unreturned subagent is still within active age or writing logs."""
    if _has_recent_subagent_log(brain_dir, sub_id, now):
        return True
    if created_ts is None:
        return True
    return (now - created_ts) <= ACTIVE_SUBAGENT_MAX_AGE_SECONDS


def _check_active_subagents(
    entries: Sequence[dict[str, Any]],
    brain_dir: Path | None,
    now: float,
) -> ActivityGuardResult | None:
    """Detect spawned subagents that have not reported completion back to the parent."""
    active_subagents: dict[str, float | None] = {}
    for obj in entries:
        entry_type = str(obj.get("type") or "")
        content = str(obj.get("content") or "")
        if entry_type == "GENERIC":
            match = _SUBAGENT_CREATED_RE.search(content)
            if match:
                active_subagents[match.group(1)] = _parse_iso_epoch(obj.get("created_at"))
            continue
        if entry_type == "SYSTEM_MESSAGE":
            sender_match = _SENDER_RE.search(content)
            if sender_match:
                active_subagents.pop(sender_match.group(1), None)

    for sub_id, created_ts in active_subagents.items():
        if _is_subagent_still_active(sub_id, created_ts, brain_dir, now):
            return ActivityGuardResult(busy=True, reason="active_subagent")
    return None


def _check_active_background_tasks(
    entries: Sequence[dict[str, Any]],
    now: float,
) -> ActivityGuardResult | None:
    """Detect running background tasks that have not emitted a completion notification."""
    active_tasks: dict[str, tuple[float | None, bool, int]] = {}
    finished_steps: set[int] = set()
    for obj in entries:
        step_idx = int(obj.get("step_index", -1))
        entry_type = str(obj.get("type") or "")
        status = str(obj.get("status") or "")
        content = str(obj.get("content") or "")
        if entry_type == "GENERIC" and status in ("DONE", "ERROR"):
            finished_steps.add(step_idx)
        if entry_type == "GENERIC" and status in RUNNING_STEP_STATUSES:
            task_match = _TASK_ID_RE.search(content)
            if task_match:
                is_timer = "Task Description: Timer:" in content
                active_tasks[task_match.group(1)] = (
                    _parse_iso_epoch(obj.get("created_at")),
                    is_timer,
                    step_idx,
                )
            continue
        if entry_type == "SYSTEM_MESSAGE":
            _clear_completed_tasks(active_tasks, content)

    for _task_id, (created_ts, _is_timer, step_idx) in active_tasks.items():
        if step_idx in finished_steps:
            continue
        if created_ts is None or (now - created_ts) <= ACTIVE_TASK_MAX_AGE_SECONDS:
            return ActivityGuardResult(busy=True, reason="active_background_task")
    return None


def _clear_completed_tasks(
    active_tasks: dict[str, tuple[float | None, bool, int]],
    content: str,
) -> None:
    """Remove background tasks completed or superseded by an incoming SYSTEM_MESSAGE."""
    sender_match = _SENDER_RE.search(content)
    if sender_match:
        active_tasks.pop(sender_match.group(1), None)
    finished_match = _TASK_FINISHED_RE.search(content)
    if finished_match:
        active_tasks.pop(finished_match.group(1), None)
    # Any arriving message cancels TimerCondition check-in timers waiting on earlier messages.
    timer_ids = [tid for tid, (_ts, is_timer, _idx) in active_tasks.items() if is_timer]
    for tid in timer_ids:
        active_tasks.pop(tid, None)


def _check_recent_project_tools(
    entries: Sequence[dict[str, Any]],
    now: float,
    tool_cooldown_s: float,
) -> ActivityGuardResult | None:
    """Suppress compaction briefly after project or coding tool executions settle."""
    if tool_cooldown_s <= 0.0:
        return None
    for obj in reversed(entries):
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        tool_calls = obj.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            continue
        has_project_tool = any(
            isinstance(call, dict) and _is_project_tool_call(call) for call in tool_calls
        )
        if not has_project_tool:
            continue
        created_ts = _parse_iso_epoch(obj.get("created_at"))
        if created_ts is not None and (now - created_ts) < tool_cooldown_s:
            return ActivityGuardResult(busy=True, reason="recent_project_activity")
        return None
    return None


def inspect_transcript_activity(
    transcript_path: Path | None,
    brain_dir: Path | None = None,
    now: float | None = None,
    tool_cooldown_s: float = PROJECT_TOOL_COOLDOWN_SECONDS,
) -> ActivityGuardResult:
    """Inspect official transcript.jsonl to verify no Antigravity project/task is running."""
    if transcript_path is None:
        return ActivityGuardResult(busy=False, reason="idle")
    entries = _parse_transcript_entries(transcript_path)
    if not entries:
        return ActivityGuardResult(busy=False, reason="idle")
    current_ts = time.time() if now is None else float(now)

    checks = (
        _check_tail_turn_activity(entries),
        _check_active_subagents(entries, brain_dir, current_ts),
        _check_active_background_tasks(entries, current_ts),
        _check_recent_project_tools(entries, current_ts, tool_cooldown_s),
    )
    for result in checks:
        if result is not None and result.busy:
            return result
    return ActivityGuardResult(busy=False, reason="idle")


class VoiceContextCompactor:
    """Stateful manager tracking voice turns, idle time, and safe auto-compaction."""

    def __init__(
        self,
        settings: CompactionSettings | None = None,
        persist_callback: Callable[[CompactionSettings], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings or CompactionSettings()
        self._persist_callback = persist_callback
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._turns: list[VoiceTurn] = []
        self._running_summary: str = ""
        self._turns_since_compaction: int = 0
        self._total_session_turns: int = 0
        self._total_user_turns: int = 0
        self._total_assistant_turns: int = 0
        self._total_raw_chars: int = 0
        self._total_chars_saved: int = 0
        self._last_activity_at: float | None = None
        self._compaction_count: int = 0
        self._rollover_count: int = 0
        self._pending_handoff: str | None = None
        self._last_compacted_at: float | None = None
        self._last_compaction_reason: str | None = None
        self._last_compression_ratio: float | None = None
        self._last_chars_before: int = 0
        self._last_chars_after: int = 0
        self._suppressed_count: int = 0
        self._last_suppressed_reason: str | None = None
        self._last_suppressed_at: float | None = None

    @property
    def settings(self) -> CompactionSettings:
        """Current validated compaction settings snapshot."""
        with self._lock:
            return self._settings

    @property
    def running_summary(self) -> str:
        """Current high-signal running memory of compacted older voice turns."""
        with self._lock:
            return self._running_summary

    @property
    def recent_turns(self) -> tuple[VoiceTurn, ...]:
        """Currently retained verbatim voice turns."""
        with self._lock:
            return tuple(self._turns)

    def touch_activity(self, ts: float | None = None) -> None:
        """Update the latest voice activity timestamp used by the idle trigger."""
        now = self._clock() if ts is None else float(ts)
        with self._lock:
            self._last_activity_at = now

    def record_turn(self, role: str, text: str, ts: float | None = None) -> None:
        """Append one substantive voice turn and advance the uncompacted turn counter."""
        cleaned = _clean_voice_text(text)
        if not cleaned:
            return
        now = self._clock() if ts is None else float(ts)
        normalized_role = "user" if role == "user" else "assistant"
        with self._lock:
            self._turns.append(VoiceTurn(role=normalized_role, text=cleaned, ts=now))
            self._turns_since_compaction += 1
            self._total_session_turns += 1
            if normalized_role == "user":
                self._total_user_turns += 1
            else:
                self._total_assistant_turns += 1
            self._total_raw_chars += len(_format_role_label(normalized_role)) + 2 + len(cleaned)
            self._last_activity_at = now

    def reset_session(self) -> None:
        """Clear buffered turns, running memory, and pending handoff for a fresh chat."""
        with self._lock:
            self._turns.clear()
            self._running_summary = ""
            self._turns_since_compaction = 0
            self._total_session_turns = 0
            self._total_user_turns = 0
            self._total_assistant_turns = 0
            self._total_raw_chars = 0
            self._total_chars_saved = 0
            self._pending_handoff = None
            self._last_activity_at = None

    def update_settings(
        self,
        enabled: bool | None = None,
        turn_threshold: int | None = None,
        idle_minutes: float | None = None,
        target_ratio: float | None = None,
        recent_turns_to_keep: int | None = None,
    ) -> dict[str, Any]:
        """Validate, apply, and optionally persist updated auto-compaction settings."""
        with self._lock:
            cur = self._settings
            updated = normalize_compaction_settings(
                enabled=cur.enabled if enabled is None else enabled,
                turn_threshold=cur.turn_threshold if turn_threshold is None else turn_threshold,
                idle_minutes=cur.idle_minutes if idle_minutes is None else idle_minutes,
                target_ratio=cur.target_ratio if target_ratio is None else target_ratio,
                recent_turns_to_keep=(
                    cur.recent_turns_to_keep
                    if recent_turns_to_keep is None
                    else recent_turns_to_keep
                ),
            )
            self._settings = updated
            if self._persist_callback is not None:
                self._persist_callback(updated)
        return self.get_state()

    def _has_enough_older_turns_locked(self) -> bool:
        """Return True when enough older turns exist beyond the verbatim recent window."""
        min_turns = self._settings.recent_turns_to_keep + MIN_OLDER_TURNS_TO_COMPACT
        return len(self._turns) >= min_turns

    def should_compact_for_turns(self) -> bool:
        """Return True when uncompacted voice turns reached the configured turn threshold."""
        with self._lock:
            if not self._settings.enabled:
                return False
            if self._turns_since_compaction < self._settings.turn_threshold:
                return False
            return self._has_enough_older_turns_locked()

    def should_compact_for_idle(self, now: float | None = None) -> bool:
        """Return True when inactivity reached the idle threshold with uncompacted turns."""
        current_ts = self._clock() if now is None else float(now)
        with self._lock:
            if not self._settings.enabled:
                return False
            if self._turns_since_compaction <= 0 or self._last_activity_at is None:
                return False
            if not self._has_enough_older_turns_locked():
                return False
            idle_threshold_s = self._settings.idle_minutes * 60.0
            return (current_ts - self._last_activity_at) >= idle_threshold_s

    def _record_suppression(self, reason: str, now: float) -> CompactionSnapshot:
        """Record a safety-guard suppression without modifying buffered turns or summary."""
        with self._lock:
            self._suppressed_count += 1
            self._last_suppressed_reason = reason
            self._last_suppressed_at = now
            chars = _measure_context_chars(self._running_summary, self._turns)
            return CompactionSnapshot(
                compacted=False,
                reason=f"suppressed:{reason}",
                summary=self._running_summary,
                recent_turns=tuple(self._turns),
                chars_before=chars,
                chars_after=chars,
                compression_ratio=1.0,
                turns_summarized=0,
                recent_turns_kept=len(self._turns),
                compacted_at=now,
            )

    def compact(
        self,
        reason: str = "manual",
        activity_guard: ActivityGuardFn | None = None,
        now: float | None = None,
    ) -> CompactionSnapshot:
        """Run guarded ~50%-target compaction, keeping recent turns verbatim."""
        current_ts = self._clock() if now is None else float(now)
        if activity_guard is not None:
            guard = activity_guard()
            if guard.busy:
                LOGGER.debug("Auto-compaction suppressed (%s): %s", reason, guard.reason)
                return self._record_suppression(guard.reason, current_ts)

        with self._lock:
            snapshot = compact_voice_context(
                turns=self._turns,
                prior_summary=self._running_summary,
                settings=self._settings,
                reason=reason,
                now=current_ts,
            )
            if not snapshot.compacted:
                return snapshot
            self._running_summary = snapshot.summary
            self._turns = list(snapshot.recent_turns)
            self._turns_since_compaction = 0
            self._compaction_count += 1
            self._last_compacted_at = snapshot.compacted_at
            self._last_compaction_reason = reason
            self._last_compression_ratio = snapshot.compression_ratio
            self._last_chars_before = snapshot.chars_before
            self._last_chars_after = snapshot.chars_after
            self._total_chars_saved += max(0, snapshot.chars_before - snapshot.chars_after)
            self._pending_handoff = build_handoff_context(snapshot.summary, snapshot.recent_turns)
            LOGGER.info(
                "Compacted voice context (%s): %d->%d chars (ratio=%.2f, summarized=%d, kept=%d)",
                reason,
                snapshot.chars_before,
                snapshot.chars_after,
                snapshot.compression_ratio,
                snapshot.turns_summarized,
                snapshot.recent_turns_kept,
            )
            return snapshot

    def maybe_compact_on_turns(
        self,
        activity_guard: ActivityGuardFn | None = None,
        now: float | None = None,
    ) -> CompactionSnapshot | None:
        """Trigger compaction if the turn-count threshold is met and no project is running."""
        if not self.should_compact_for_turns():
            return None
        return self.compact(reason="turn_threshold", activity_guard=activity_guard, now=now)

    def maybe_compact_on_idle(
        self,
        activity_guard: ActivityGuardFn | None = None,
        now: float | None = None,
    ) -> CompactionSnapshot | None:
        """Trigger compaction if the idle timer elapsed and no project is running."""
        if not self.should_compact_for_idle(now=now):
            return None
        return self.compact(reason="idle_timeout", activity_guard=activity_guard, now=now)

    def peek_pending_handoff(self) -> str | None:
        """Return the staged compacted handoff prompt without consuming it."""
        with self._lock:
            return self._pending_handoff

    def mark_rollover_applied(self) -> None:
        """Clear pending handoff and increment rollover count after bridge rollover succeeds."""
        with self._lock:
            self._pending_handoff = None
            self._rollover_count += 1

    def clear_pending_handoff(self) -> None:
        """Clear any staged compacted handoff without incrementing rollover count."""
        with self._lock:
            self._pending_handoff = None

    def _context_fullness_percent_locked(self) -> int:
        """Compute 0..100 progress toward the configured auto-compaction turn threshold."""
        threshold = max(1, self._settings.turn_threshold)
        ratio = self._turns_since_compaction / float(threshold)
        return min(100, max(0, int(round(ratio * 100.0))))

    def get_session_usage(self) -> dict[str, Any]:
        """Return live voice session turn count, token estimates, and compaction savings."""
        with self._lock:
            active_chars = _measure_context_chars(self._running_summary, self._turns)
            summary_chars = len(self._running_summary)
            return {
                "sessionTurns": self._total_session_turns,
                "userTurns": self._total_user_turns,
                "assistantTurns": self._total_assistant_turns,
                "bufferedTurns": len(self._turns),
                "turnsSinceCompaction": self._turns_since_compaction,
                "turnThreshold": self._settings.turn_threshold,
                "contextFullnessPercent": self._context_fullness_percent_locked(),
                "activeContextChars": active_chars,
                "activeContextTokensEst": estimate_tokens(active_chars),
                "summaryChars": summary_chars,
                "summaryTokensEst": estimate_tokens(summary_chars),
                "sessionCharsTotal": self._total_raw_chars,
                "sessionTokensEst": estimate_tokens(self._total_raw_chars),
                "charsSavedByCompaction": self._total_chars_saved,
                "tokensSavedByCompactionEst": estimate_tokens(self._total_chars_saved),
                "compactionCount": self._compaction_count,
                "rolloverCount": self._rollover_count,
            }

    def get_state(
        self,
        activity_guard: ActivityGuardFn | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return non-sensitive auto-compaction settings and telemetry for API responses."""
        current_ts = self._clock() if now is None else float(now)
        guard = activity_guard() if activity_guard is not None else ActivityGuardResult(False)
        with self._lock:
            cfg = self._settings
            active_chars = _measure_context_chars(self._running_summary, self._turns)
            idle_seconds = (
                round(max(0.0, current_ts - self._last_activity_at), 1)
                if self._last_activity_at is not None
                else 0.0
            )
            return {
                "enabled": cfg.enabled,
                "turnThreshold": cfg.turn_threshold,
                "idleMinutes": cfg.idle_minutes,
                "targetRatio": cfg.target_ratio,
                "recentTurnsToKeep": cfg.recent_turns_to_keep,
                "bounds": {
                    "turnThreshold": {
                        "min": MIN_COMPACT_TURN_THRESHOLD,
                        "max": MAX_COMPACT_TURN_THRESHOLD,
                    },
                    "idleMinutes": {
                        "min": MIN_COMPACT_IDLE_MINUTES,
                        "max": MAX_COMPACT_IDLE_MINUTES,
                    },
                    "targetRatio": {
                        "min": MIN_COMPACT_TARGET_RATIO,
                        "max": MAX_COMPACT_TARGET_RATIO,
                    },
                    "recentTurnsToKeep": {
                        "min": MIN_RECENT_TURNS_KEEP,
                        "max": MAX_RECENT_TURNS_KEEP,
                    },
                },
                "sessionTurns": self._total_session_turns,
                "bufferedTurns": len(self._turns),
                "turnsSinceCompaction": self._turns_since_compaction,
                "contextFullnessPercent": self._context_fullness_percent_locked(),
                "activeContextChars": active_chars,
                "activeContextTokensEst": estimate_tokens(active_chars),
                "charsSavedTotal": self._total_chars_saved,
                "tokensSavedEst": estimate_tokens(self._total_chars_saved),
                "compactionCount": self._compaction_count,
                "rolloverPending": self._pending_handoff is not None,
                "rolloverCount": self._rollover_count,
                "hasSummary": bool(self._running_summary),
                "summaryChars": len(self._running_summary),
                "lastCompactedAt": self._last_compacted_at,
                "lastCompactionReason": self._last_compaction_reason,
                "lastCompressionRatio": self._last_compression_ratio,
                "lastCharsBefore": self._last_chars_before,
                "lastCharsAfter": self._last_chars_after,
                "suppressedCount": self._suppressed_count,
                "lastSuppressedReason": self._last_suppressed_reason,
                "lastSuppressedAt": self._last_suppressed_at,
                "idleSeconds": idle_seconds,
                "projectBusy": guard.busy,
                "projectBusyReason": guard.reason,
            }
