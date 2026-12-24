"""Unit and integration tests for AntiSpeak native voice context auto-compaction."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import time

import httpx
import pytest

from server.antigravity_bridge import AntigravityBridge
from server.config import load_config
from server.context_compactor import (
    DEFAULT_COMPACT_IDLE_MINUTES,
    DEFAULT_COMPACT_TARGET_RATIO,
    DEFAULT_COMPACT_TURN_THRESHOLD,
    DEFAULT_RECENT_TURNS_KEEP,
    ActivityGuardResult,
    CompactionSettings,
    VoiceContextCompactor,
    VoiceTurn,
    build_handoff_context,
    compact_voice_context,
    inspect_transcript_activity,
    normalize_compaction_settings,
)
from server.lan_app import create_lan_app
from server.local_app import create_local_app
from server.runtime_settings import (
    load_runtime_settings,
    update_runtime_settings,
)
from server.security import SecurityManager
from server.tts import SpeechSynthesizer
from server.voice_session import VoiceSessionHub


def _iso_utc(epoch_seconds: float) -> str:
    """Format epoch seconds as an Antigravity ISO-8601 UTC timestamp."""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sample_voice_turns(count: int = 25, start_ts: float = 1_700_000_000.0) -> list[VoiceTurn]:
    """Build a realistic mixed voice conversation with decisions, technical details, and filler."""
    templates = [
        ("user", "Let's configure the talking side to use Gemini Helium at low effort for fast replies."),
        ("assistant", "Configured talkModel gemini-helium with low effort in server/runtime_settings.py."),
        ("user", "Okay, thanks."),
        ("assistant", "Anytime!"),
        ("user", "Always delegate heavy coding tasks to Orchestrator Neon instead of running them inline."),
        ("assistant", "Saved codingModel orchestrator-neon and announced delegation on the active bridge."),
        ("user", "I want auto-compaction at 50% compression every 25 turns or 12 minutes of idle time."),
        ("assistant", "Good target: summarize older turns into running memory while keeping the last 8 turns verbatim."),
        ("user", "Never compact while a project, build, or subagent task is actively running."),
        ("assistant", "Agreed, we will check both live voice session state and transcript.jsonl activity guards."),
        ("user", "Sounds good."),
        ("assistant", "Great!"),
        ("user", "Should settings persist in var/runtime_settings.json with 0600 owner-only permissions?"),
        ("assistant", "Yes, update_runtime_settings writes atomically with 0600 mode and preserves GPU and model fields."),
        ("user", "What about the LAN and local settings endpoints in server/lan_app.py and server/local_app.py?"),
        ("assistant", "Both GET and POST /api/v1/settings plus /api/v1/status will expose compaction configuration and stats."),
        ("user", "Keep the voice summary concise so immediate replies stay sharp and never feel dumbed down."),
        ("assistant", "We will extract decisions, preferences, technical identifiers, and open threads while dropping filler."),
        ("user", "Can we also verify the live server health on ports 8765 and 8766 after restarting?"),
        ("assistant", "Yes, we will verify /api/v1/health on 8765 and /api/v1/status on 8766 and re-attach the conversation."),
        ("user", "Remember to keep conditional nesting at 2 levels max and use Final constants everywhere."),
        ("assistant", "Will follow AGENTS.md, CODING_STANDARDS.md, and SECURITY_GUIDANCE.md strictly."),
        ("user", "Did we keep the Kokoro HD voices and Whisper CUDA toggle untouched?"),
        ("assistant", "Yes, voice_settings.json and Whisper GPU settings remain untouched and fully compatible."),
        ("user", "Awesome, let's check the latest recent context verbatim before moving to the next step."),
    ]
    turns: list[VoiceTurn] = []
    for idx in range(count):
        role, text = templates[idx % len(templates)]
        suffix = "" if idx < len(templates) else f" (round {idx + 1})"
        turns.append(VoiceTurn(role=role, text=f"{text}{suffix}", ts=start_ts + idx * 15.0))
    return turns


def test_50_percent_compression_preserves_recent_turns_and_signal() -> None:
    """Compaction hits ~50% target, preserves last 8-10 turns verbatim, and retains key decisions."""
    turns = _sample_voice_turns(25)
    settings = CompactionSettings(
        enabled=True,
        turn_threshold=25,
        idle_minutes=12.0,
        target_ratio=0.50,
        recent_turns_to_keep=8,
    )
    snapshot = compact_voice_context(turns, prior_summary="", settings=settings, reason="turn_threshold")

    assert snapshot.compacted is True
    assert snapshot.reason == "turn_threshold"
    assert snapshot.turns_summarized == 17
    assert snapshot.recent_turns_kept == 8
    # Last 8 turns must be preserved 100% verbatim in exact order.
    assert snapshot.recent_turns == tuple(turns[-8:])
    # Overall compacted context should land right around the 50% compression target.
    assert 0.35 <= snapshot.compression_ratio <= 0.58
    assert snapshot.chars_after < snapshot.chars_before * 0.60
    # High-signal decisions and technical details must survive in running memory.
    lower_summary = snapshot.summary.lower()
    assert "decisions:" in lower_summary
    assert snapshot.summary.count("\n- ") >= 2
    assert (
        "50%" in lower_summary
        or "25 turns" in lower_summary
        or "runtime_settings.py" in lower_summary
        or "runtime_settings.json" in lower_summary
    )
    # Pure filler chatter must not waste summary budget.
    assert "Anytime!" not in snapshot.summary

    handoff = build_handoff_context(snapshot.summary, snapshot.recent_turns)
    assert "[AntiSpeak Compacted Voice Context" in handoff
    assert turns[-1].text in handoff
    assert turns[-8].text in handoff

    # Rolling second compaction merges prior memory and stays bounded.
    more_turns = list(snapshot.recent_turns) + _sample_voice_turns(25, start_ts=1_700_010_000.0)
    second = compact_voice_context(
        more_turns, prior_summary=snapshot.summary, settings=settings, reason="turn_threshold"
    )
    assert second.compacted is True
    assert second.recent_turns == tuple(more_turns[-8:])
    assert second.compression_ratio <= 0.58


def test_turn_threshold_trigger_and_counter_reset() -> None:
    """Compactor triggers at configured turn threshold (default 25) and resets turn counter."""
    now = 1_700_000_000.0
    compactor = VoiceContextCompactor(clock=lambda: now)
    assert compactor.settings == CompactionSettings(
        enabled=True,
        turn_threshold=DEFAULT_COMPACT_TURN_THRESHOLD,
        idle_minutes=DEFAULT_COMPACT_IDLE_MINUTES,
        target_ratio=DEFAULT_COMPACT_TARGET_RATIO,
        recent_turns_to_keep=DEFAULT_RECENT_TURNS_KEEP,
    )

    sample = _sample_voice_turns(25)
    for turn in sample[:24]:
        compactor.record_turn(turn.role, turn.text, ts=now)
        now += 10.0
    assert compactor.should_compact_for_turns() is False
    assert compactor.maybe_compact_on_turns() is None

    # Reaching the 25th turn triggers compaction cleanly.
    compactor.record_turn(sample[24].role, sample[24].text, ts=now)
    assert compactor.should_compact_for_turns() is True
    snap = compactor.maybe_compact_on_turns(activity_guard=lambda: ActivityGuardResult(False))
    assert snap is not None
    assert snap.compacted is True
    assert snap.reason == "turn_threshold"
    assert snap.recent_turns_kept == 8

    state = compactor.get_state()
    assert state["turnsSinceCompaction"] == 0
    assert state["compactionCount"] == 1
    assert state["rolloverPending"] is True
    assert state["lastCompactionReason"] == "turn_threshold"
    assert state["bufferedTurns"] == 8
    # Must not immediately re-trigger on the next check.
    assert compactor.maybe_compact_on_turns() is None


def test_idle_timer_trigger_respects_delay_and_activity_reset() -> None:
    """Idle compaction fires only after configured idle minutes with uncompacted turns."""
    now = 1_700_000_000.0
    compactor = VoiceContextCompactor(clock=lambda: now)
    sample = _sample_voice_turns(12)
    for idx, turn in enumerate(sample):
        now = 1_700_000_000.0 + idx * 5.0
        compactor.record_turn(turn.role, turn.text, ts=now)

    # 11 minutes 59 seconds idle must not fire (default is 12 minutes).
    now += (12 * 60) - 1
    assert compactor.should_compact_for_idle(now=now) is False
    assert compactor.maybe_compact_on_idle(now=now) is None

    # New activity resets the idle timer.
    compactor.touch_activity(ts=now)
    now += 11 * 60
    assert compactor.maybe_compact_on_idle(now=now) is None

    # Crossing 12 minutes idle triggers idle_timeout compaction.
    now += 61.0
    snap = compactor.maybe_compact_on_idle(
        activity_guard=lambda: ActivityGuardResult(False), now=now
    )
    assert snap is not None
    assert snap.compacted is True
    assert snap.reason == "idle_timeout"
    assert snap.recent_turns_kept == 8
    assert snap.turns_summarized == 4

    # Waiting another 20 minutes with zero new turns must not compact again.
    now += 20 * 60
    assert compactor.maybe_compact_on_idle(now=now) is None


def test_transcript_activity_guard_detects_running_projects_and_subagents(tmp_path: Path) -> None:
    """Transcript guard blocks compaction during active turns, subagents, tasks, and tool cooldowns."""
    base_ts = 1_700_000_000.0
    brain_dir = tmp_path / "brain"
    conv_dir = brain_dir / "conv-main" / ".system_generated" / "logs"
    conv_dir.mkdir(parents=True)
    transcript = conv_dir / "transcript.jsonl"

    def write_entries(entries: list[dict[str, object]]) -> None:
        transcript.write_text(
            "\n".join(json.dumps(item) for item in entries) + "\n",
            encoding="utf-8",
        )

    # 1. Pure completed voice exchange is immediately idle.
    write_entries(
        [
            {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": _iso_utc(base_ts)},
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 1),
                "content": "Sure, sounds good.",
            },
        ]
    )
    assert inspect_transcript_activity(transcript, brain_dir, now=base_ts + 2).busy is False

    # 2. In-flight USER_INPUT with no terminal reply is busy.
    write_entries(
        [
            {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": _iso_utc(base_ts)},
        ]
    )
    res_turn = inspect_transcript_activity(transcript, brain_dir, now=base_ts + 5)
    assert res_turn.busy is True
    assert res_turn.reason == "transcript_turn_active"

    # 3. Spawned subagent without completion SYSTEM_MESSAGE blocks compaction.
    sub_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    write_entries(
        [
            {
                "step_index": 10,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts),
                "tool_calls": [{"name": "invoke_subagent"}],
            },
            {
                "step_index": 11,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 1),
                "content": f'Created the following subagent:\n{{"conversationId": "{sub_id}"}}',
            },
            {
                "step_index": 12,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 2),
                "content": "Handed off to Orchestrator Neon.",
            },
        ]
    )
    res_sub = inspect_transcript_activity(transcript, brain_dir, now=base_ts + 120)
    assert res_sub.busy is True
    assert res_sub.reason == "active_subagent"

    # 4. Once the subagent replies and tool cooldown passes, guard clears to idle.
    write_entries(
        [
            {
                "step_index": 10,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts),
                "tool_calls": [{"name": "invoke_subagent"}],
            },
            {
                "step_index": 11,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 1),
                "content": f'Created the following subagent:\n{{"conversationId": "{sub_id}"}}',
            },
            {
                "step_index": 13,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 30),
                "content": f"[Message] sender={sub_id} content=Done",
            },
            {
                "step_index": 14,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 31),
                "content": "All tests passed.",
            },
        ]
    )
    assert inspect_transcript_activity(transcript, brain_dir, now=base_ts + 90).busy is False

    # 5. Active background task blocks compaction, while completed task and superseded timer clear.
    write_entries(
        [
            {
                "step_index": 20,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": _iso_utc(base_ts),
                "content": "Tool is running as a background task with task id: conv-main/task-20\nTask Description: pytest",
            },
            {
                "step_index": 21,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 2),
                "content": "Running tests now.",
            },
        ]
    )
    res_task = inspect_transcript_activity(transcript, brain_dir, now=base_ts + 120)
    assert res_task.busy is True
    assert res_task.reason == "active_background_task"

    write_entries(
        [
            {
                "step_index": 20,
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": _iso_utc(base_ts),
                "content": "Tool is running as a background task with task id: conv-main/task-20\nTask Description: Timer: 5m",
            },
            {
                "step_index": 21,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 10),
                "content": "[Message] sender=other-subagent content=Finished",
            },
            {
                "step_index": 22,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 12),
                "content": "Finished.",
            },
        ]
    )
    assert inspect_transcript_activity(transcript, brain_dir, now=base_ts + 120).busy is False

    # 6. Recent coding tool call triggers cooldown, then clears after 60 seconds.
    write_entries(
        [
            {
                "step_index": 30,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts),
                "tool_calls": [{"name": "edit_file"}],
            },
            {
                "step_index": 31,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(base_ts + 2),
                "content": "Edited server/lan_app.py.",
            },
        ]
    )
    res_cool = inspect_transcript_activity(transcript, brain_dir, now=base_ts + 25)
    assert res_cool.busy is True
    assert res_cool.reason == "recent_project_activity"
    assert inspect_transcript_activity(transcript, brain_dir, now=base_ts + 65).busy is False


@pytest.mark.asyncio
async def test_voice_session_suppresses_compaction_when_busy_and_compacts_when_idle(
    tmp_path: Path,
) -> None:
    """VoiceSessionHub blocks compaction during speaking/thinking/STT/ETA/projects and allows when idle."""

    class FakeWs:
        def __init__(self) -> None:
            self.frames: list[dict[str, object]] = []

        async def send_text(self, text: str) -> None:
            self.frames.append(json.loads(text))

        async def send_bytes(self, _data: bytes) -> None:
            return None

    class FakeStt:
        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "piper"

        def __init__(self) -> None:
            self.spoken: list[str] = []

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "piper",
                "active": {"engine": "piper", "voiceLabel": "Joe", "styleLabel": "Natural"},
            }

        async def synthesize_pcm_stream(self, text: str):
            self.spoken.append(text)

            async def _gen():
                yield bytes(int(24000 * 0.02) * 2)

            return self.sample_rate, _gen()

    now = 1_700_000_000.0
    compactor = VoiceContextCompactor(
        settings=CompactionSettings(
            enabled=True,
            turn_threshold=10,
            idle_minutes=1.0,
            target_ratio=0.50,
            recent_turns_to_keep=4,
        ),
        clock=lambda: now,
    )
    bridge = AntigravityBridge(brain_dir=tmp_path / "brain")
    bridge.attach_conversation("conv-voice-1")
    tts = FakeTts()
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=tts,  # type: ignore[arg-type]
        bridge=bridge,
        compactor=compactor,
        idle_check_interval_s=0.05,
    )
    await hub.attach_websocket(FakeWs(), "Test Phone")  # type: ignore[arg-type]

    for turn in _sample_voice_turns(10):
        compactor.record_turn(turn.role, turn.text, ts=now)
        now += 2.0

    # Active user speech suppresses compaction.
    hub._user_speaking = True
    snap_speaking = hub.evaluate_turn_compaction(now=now)
    assert snap_speaking is not None and snap_speaking.compacted is False
    assert snap_speaking.reason == "suppressed:user_speaking"
    hub._user_speaking = False

    # Active thinking / ETA loop suppresses compaction.
    hub._state = "thinking"
    snap_thinking = hub.evaluate_turn_compaction(now=now)
    assert snap_thinking is not None and snap_thinking.compacted is False
    assert snap_thinking.reason == "suppressed:thinking_loop"
    hub._state = "listening"

    # Active STT lock suppresses compaction.
    async with hub._stt_lock:
        snap_stt = hub.evaluate_turn_compaction(now=now)
        assert snap_stt is not None and snap_stt.compacted is False
        assert snap_stt.reason == "suppressed:stt_busy"

    # Pending bridge reply suppresses compaction.
    hub._awaiting_reply = True
    snap_wait = hub.evaluate_turn_compaction(now=now)
    assert snap_wait is not None and snap_wait.compacted is False
    assert snap_wait.reason == "suppressed:awaiting_reply"
    hub._awaiting_reply = False

    # Active subagent in linked transcript suppresses compaction.
    log_dir = tmp_path / "brain" / "conv-voice-1" / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "transcript.jsonl"
    log_file.write_text(
        json.dumps(
            {
                "step_index": 5,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": _iso_utc(now),
                "content": 'Created the following subagent:\n{"conversationId": "11111111-2222-3333-4444-555555555555"}',
            }
        )
        + "\n",
        encoding="utf-8",
    )
    snap_project = hub.evaluate_turn_compaction(now=now)
    assert snap_project is not None and snap_project.compacted is False
    assert snap_project.reason == "suppressed:active_subagent"

    # Clear the active subagent; idle monitor now compacts cleanly with zero unsolicited TTS.
    log_file.write_text(
        json.dumps(
            {
                "step_index": 6,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso_utc(now),
                "content": "All done.",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    now += 70.0
    hub.start_compaction_monitor()
    await asyncio.sleep(0.12)
    await hub.stop_compaction_monitor()

    state = hub.get_compaction_state()
    assert state["compactionCount"] == 1
    assert state["lastCompactionReason"] == "idle_timeout"
    assert state["suppressedCount"] == 5
    assert bridge.has_pending_handoff is True
    # Background idle compaction must never play unsolicited audio.
    assert tts.spoken == []


@pytest.mark.asyncio
async def test_bridge_compacted_rollover_and_project_abort(tmp_path: Path) -> None:
    """Bridge rolls over to a fresh compacted conversation when idle, or stays put if a project starts."""
    brain_dir = tmp_path / "brain"
    bridge = AntigravityBridge(brain_dir=brain_dir, settings_path=tmp_path / "runtime_settings.json")
    bridge._agentapi = "/fake/agentapi"
    bridge.attach_conversation("11111111-1111-1111-1111-111111111111")

    calls: list[list[str]] = []

    async def fake_run(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        if args[0] == "new-conversation":
            return 0, "22222222-2222-2222-2222-222222222222", ""
        return 0, "ok", ""

    bridge._run_agentapi = fake_run  # type: ignore[method-assign]

    handoff = "[AntiSpeak Compacted Voice Context]\nRunning memory: keep replies sharp."
    bridge.stage_compacted_handoff(handoff)
    assert bridge.has_pending_handoff is True

    # Idle rollover starts a fresh voice conversation seeded with compacted context.
    res = await bridge.send_user_utterance("What should we tackle next?")
    assert res["status"] == "sent"
    assert res.get("compactedRollover") == "true"
    assert bridge.conversation_id == "22222222-2222-2222-2222-222222222222"
    assert bridge.has_pending_handoff is False
    assert bridge.rollover_count == 1
    assert calls[0][0] == "new-conversation"
    assert handoff in calls[0][-1]
    assert "What should we tackle next?" in calls[0][-1]

    # If a subagent becomes active before the next utterance, rollover aborts to preserve the project.
    bridge.stage_compacted_handoff(handoff)
    log_dir = brain_dir / "22222222-2222-2222-2222-222222222222" / ".system_generated" / "logs"
    log_dir.mkdir(parents=True)
    (log_dir / "transcript.jsonl").write_text(
        json.dumps(
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "created_at": _iso_utc(time.time()),
                "content": 'Created the following subagent:\n{"conversationId": "33333333-3333-3333-3333-333333333333"}',
            }
        )
        + "\n",
        encoding="utf-8",
    )
    res2 = await bridge.send_user_utterance("Keep going on that build.")
    assert res2["status"] == "sent"
    assert "compactedRollover" not in res2
    assert bridge.conversation_id == "22222222-2222-2222-2222-222222222222"
    assert bridge.has_pending_handoff is False
    assert calls[1][0] == "send-message"


def test_runtime_settings_persists_compaction_without_clobbering_siblings(tmp_path: Path) -> None:
    """Compaction settings persist with 0600 permissions and never overwrite GPU or model fields."""
    settings_path = tmp_path / "runtime_settings.json"

    # Seed GPU and Antigravity model preferences first.
    update_runtime_settings(
        settings_path,
        gpu_acceleration=False,
        talk_model="gemini-helium",
        talk_effort="low",
        coding_model="orchestrator-neon",
        coding_effort="",
    )
    # Update only compaction fields and verify clamping + sibling preservation.
    updated = update_runtime_settings(
        settings_path,
        auto_compact_enabled=True,
        auto_compact_turn_threshold=28,
        auto_compact_idle_minutes=14.5,
        auto_compact_target_ratio=0.52,
        auto_compact_recent_turns=10,
    )
    assert stat.S_IMODE(os.stat(settings_path).st_mode) == 0o600
    assert updated.gpu_acceleration is False
    assert updated.talk_model == "gemini-helium"
    assert updated.talk_effort == "low"
    assert updated.coding_model == "orchestrator-neon"
    assert updated.auto_compact_turn_threshold == 28
    assert updated.auto_compact_idle_minutes == 14.5
    assert updated.auto_compact_target_ratio == 0.52
    assert updated.auto_compact_recent_turns == 10

    # Updating GPU afterward must preserve all compaction and Antigravity model fields.
    after_gpu = update_runtime_settings(settings_path, gpu_acceleration=True)
    reloaded = load_runtime_settings(settings_path)
    assert reloaded == after_gpu
    assert reloaded.gpu_acceleration is True
    assert reloaded.talk_model == "gemini-helium"
    assert reloaded.coding_model == "orchestrator-neon"
    assert reloaded.auto_compact_turn_threshold == 28
    assert reloaded.auto_compact_idle_minutes == 14.5
    assert reloaded.auto_compact_recent_turns == 10

    # Out-of-bounds values clamp cleanly without raising.
    clamped = normalize_compaction_settings(
        enabled=False,
        turn_threshold=999,
        idle_minutes=0.1,
        target_ratio=0.05,
        recent_turns_to_keep=99,
    )
    assert clamped.enabled is False
    assert clamped.turn_threshold == 200
    assert clamped.idle_minutes == 1.0
    assert clamped.target_ratio == 0.25
    assert clamped.recent_turns_to_keep == 20


@pytest.mark.asyncio
async def test_lan_and_local_compaction_settings_and_status_apis(tmp_path: Path) -> None:
    """LAN and local /api/v1/settings and /api/v1/status expose and persist compaction cleanly."""

    class FakeStt:
        def __init__(self) -> None:
            self.enabled = True

        def get_acceleration_state(self) -> dict[str, object]:
            return {
                "gpuEnabled": self.enabled,
                "gpuAvailable": True,
                "whisperDevice": "cuda" if self.enabled else "cpu",
            }

        def set_gpu_enabled(self, enabled: bool) -> dict[str, object]:
            self.enabled = bool(enabled)
            return self.get_acceleration_state()

    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge(
        brain_dir=tmp_path / "brain",
        settings_path=cfg.runtime_settings_path,
    )
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=tts,
        bridge=bridge,
        settings_path=cfg.runtime_settings_path,
    )

    code = security.get_pairing_info()["code"]
    token = security.pair_device("127.0.0.1", code, "Test Phone")
    assert token is not None
    headers = {"Authorization": f"Bearer {token}"}

    lan_app = create_lan_app(cfg, security, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=lan_app, client=("127.0.0.1", 50000)),
        base_url="https://127.0.0.1",
    ) as client:
        assert (await client.get("/api/v1/settings")).status_code == 401
        initial = await client.get("/api/v1/settings", headers=headers)
        assert initial.status_code == 200
        assert initial.json()["compaction"]["turnThreshold"] == 25
        assert initial.json()["compaction"]["idleMinutes"] == 12.0

        updated = await client.post(
            "/api/v1/settings",
            json={
                "talkModel": "gemini-helium",
                "talkEffort": "low",
                "autoCompactTurnThreshold": 24,
                "autoCompactIdleMinutes": 15.0,
                "autoCompactRecentTurns": 10,
            },
            headers=headers,
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["gpuEnabled"] is True
        assert body["antigravity"]["talkModel"] == "gemini-helium"
        assert body["compaction"]["turnThreshold"] == 24
        assert body["compaction"]["idleMinutes"] == 15.0
        assert body["compaction"]["recentTurnsToKeep"] == 10

    local_app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1"
    ) as client:
        status_resp = await client.get("/api/v1/status")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["compaction"]["turnThreshold"] == 24
        assert status_body["compaction"]["idleMinutes"] == 15.0
        assert status_body["session"]["autoCompactEnabled"] is True

        local_post = await client.post(
            "/api/v1/settings",
            json={"autoCompactTurnThreshold": 26, "autoCompactEnabled": True},
        )
        assert local_post.status_code == 200
        assert local_post.json()["compaction"]["turnThreshold"] == 26
        assert local_post.json()["antigravity"]["talkModel"] == "gemini-helium"

        # Verify persisted settings file retains all sibling fields.
        persisted = load_runtime_settings(cfg.runtime_settings_path)
        assert persisted.talk_model == "gemini-helium"
        assert persisted.auto_compact_turn_threshold == 26
        assert persisted.auto_compact_idle_minutes == 15.0
        assert persisted.auto_compact_recent_turns == 10

        # Populate turns and trigger manual compaction endpoint.
        for turn in _sample_voice_turns(14):
            hub._compactor.record_turn(turn.role, turn.text)
        run_resp = await client.post("/api/v1/compaction/run")
        assert run_resp.status_code == 200
        assert run_resp.json()["compacted"] is True
        assert run_resp.json()["recentTurnsKept"] == 10
        assert run_resp.json()["turnsSummarized"] == 4
