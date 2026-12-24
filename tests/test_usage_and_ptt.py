"""Unit and API tests for session usage readout, LAN compaction trigger, and Push-to-Talk."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from server.antigravity_bridge import AntigravityBridge
from server.config import INPUT_FRAME_SAMPLES, INPUT_SAMPLE_RATE, load_config
from server.context_compactor import CompactionSettings, VoiceContextCompactor
from server.lan_app import create_lan_app
from server.local_app import create_local_app
from server.security import SecurityManager
from server.tts import SpeechSynthesizer
from server.usage_tracker import (
    AntigravityQuotaProbe,
    estimate_tokens,
    parse_agy_usage_json,
)
from server.voice_session import (
    INPUT_MODE_ALWAYS_LISTENING,
    INPUT_MODE_PUSH_TO_TALK,
    VoiceSessionHub,
)


def _speech_frame(frame_index: int = 0) -> bytes:
    """Create one 20 ms 400 Hz PCM16 speech-like test frame."""
    start = frame_index * INPUT_FRAME_SAMPLES
    idx = np.arange(start, start + INPUT_FRAME_SAMPLES, dtype=np.float32)
    wave = np.sin(2.0 * np.pi * 400.0 * idx / float(INPUT_SAMPLE_RATE)) * 0.28
    return (np.clip(wave, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


def test_usage_tracker_token_estimation_and_agy_json_parsing() -> None:
    """Token estimator and official `agy usage --json` parser handle valid and invalid payloads."""
    assert estimate_tokens(0) == 0
    assert estimate_tokens(-5) == 0
    assert estimate_tokens(3) == 1
    assert estimate_tokens(400) == 100

    valid_payload = json.dumps(
        {
            "command": {
                "data": {
                    "groups": [
                        {
                            "label": "Gemini 2.5",
                            "buckets": [
                                {
                                    "id": "gemini-5h",
                                    "label": "5h Window",
                                    "remaining_fraction": 0.82,
                                    "reset_time": "2026-12-24T08:00:00Z",
                                },
                                {
                                    "id": "gemini-7d",
                                    "label": "Weekly",
                                    "remaining_fraction": 0.64,
                                    "reset_time": "2026-12-30T00:00:00Z",
                                },
                            ],
                        }
                    ]
                }
            }
        }
    )
    parsed = parse_agy_usage_json(valid_payload, checked_at=1000.0)
    assert parsed["available"] is True
    assert parsed["source"] == "agy_cli"
    assert parsed["lowestRemainingPercent"] == 64
    assert len(parsed["buckets"]) == 2
    assert parsed["buckets"][0]["remainingPercent"] == 82
    assert parsed["buckets"][0]["resetTime"] == "2026-12-24T08:00:00Z"
    assert "5h Window: 82%" in parsed["summary"]

    # Top-level buckets fallback also parses cleanly.
    top_level = json.dumps(
        {"buckets": [{"id": "pro", "remainingFraction": 0.91, "resetTime": "2026-12-25T00:00:00Z"}]}
    )
    parsed_top = parse_agy_usage_json(top_level, checked_at=1005.0)
    assert parsed_top["available"] is True
    assert parsed_top["lowestRemainingPercent"] == 91

    # Invalid JSON and empty payloads explicitly report unavailable.
    bad = parse_agy_usage_json("not-json", checked_at=1010.0)
    assert bad["available"] is False
    assert bad["lowestRemainingPercent"] is None
    empty = parse_agy_usage_json("{}", checked_at=1011.0)
    assert empty["available"] is False


def test_quota_probe_missing_cli_error_sanitization_and_ttl_cache() -> None:
    """AntigravityQuotaProbe handles missing agy, caches hits, and surfaces CLI errors safely."""
    now = 5000.0

    # Missing CLI never attempts a subprocess and reports unavailable cleanly.
    missing_probe = AntigravityQuotaProbe(
        binary_finder=lambda: None,
        clock=lambda: now,
    )
    snap_missing = missing_probe.refresh_sync()
    assert snap_missing["available"] is False
    assert snap_missing["source"] == "unavailable"
    assert "agy" in snap_missing["reason"]

    # Installed CLI caches output within TTL and refreshes when expired or forced.
    calls = 0

    def fake_runner(_binary: str) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return (
                0,
                json.dumps({"buckets": [{"id": "flash", "label": "Flash", "remaining_fraction": 0.75}]}),
                "",
            )
        return 1, "", "  Not authenticated   — run agy login  "

    probe = AntigravityQuotaProbe(
        binary_finder=lambda: "/usr/local/bin/agy",
        command_runner=fake_runner,
        cache_ttl_s=60.0,
        clock=lambda: now,
    )
    first = probe.refresh_sync()
    assert first["available"] is True
    assert first["lowestRemainingPercent"] == 75
    assert calls == 1

    # Within TTL returns cached value without re-invoking subprocess.
    now += 30.0
    second = probe.refresh_sync()
    assert second["lowestRemainingPercent"] == 75
    assert calls == 1

    # Forced refresh invokes CLI again and reports failure explicitly as unavailable.
    third = probe.refresh_sync(force=True)
    assert third["available"] is False
    assert third["source"] == "agy_cli"
    assert "Not authenticated" in third["reason"]
    assert calls == 2


def test_compactor_tracks_cumulative_session_usage_and_savings() -> None:
    """VoiceContextCompactor reports live fullness, estimated tokens, savings, and resets cleanly."""
    compactor = VoiceContextCompactor(
        settings=CompactionSettings(
            enabled=True,
            turn_threshold=10,
            idle_minutes=12.0,
            target_ratio=0.50,
            recent_turns_to_keep=4,
        )
    )
    for idx in range(10):
        role = "user" if idx % 2 == 0 else "assistant"
        compactor.record_turn(
            role,
            f"Turn {idx + 1}: configure threshold 10 and keep file server/voice_session.py clean.",
        )

    before = compactor.get_session_usage()
    assert before["sessionTurns"] == 10
    assert before["userTurns"] == 5
    assert before["assistantTurns"] == 5
    assert before["contextFullnessPercent"] == 100
    assert before["activeContextChars"] > 0
    assert before["activeContextTokensEst"] == estimate_tokens(before["activeContextChars"])
    assert before["tokensSavedByCompactionEst"] == 0

    snap = compactor.compact(reason="manual")
    assert snap.compacted is True

    after = compactor.get_session_usage()
    assert after["sessionTurns"] == 10
    assert after["turnsSinceCompaction"] == 0
    assert after["contextFullnessPercent"] == 0
    assert after["charsSavedByCompaction"] == max(0, snap.chars_before - snap.chars_after)
    assert after["tokensSavedByCompactionEst"] > 0
    assert after["compactionCount"] == 1

    compactor.reset_session()
    reset = compactor.get_session_usage()
    assert reset["sessionTurns"] == 0
    assert reset["sessionCharsTotal"] == 0
    assert reset["charsSavedByCompaction"] == 0


@pytest.mark.asyncio
async def test_lan_and_local_compaction_run_and_usage_endpoints(tmp_path: Path) -> None:
    """LAN endpoints enforce Bearer auth for compaction/run and usage, matching loopback data."""

    class FakeStt:
        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    quota_probe = AntigravityQuotaProbe(
        binary_finder=lambda: "/fake/agy",
        command_runner=lambda _bin: (
            0,
            json.dumps({"buckets": [{"id": "5h", "label": "5h Pool", "remaining_fraction": 0.88}]}),
            "",
        ),
    )

    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge(brain_dir=tmp_path / "brain", settings_path=cfg.runtime_settings_path)
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    compactor = VoiceContextCompactor(
        settings=CompactionSettings(
            enabled=True,
            turn_threshold=12,
            idle_minutes=10.0,
            target_ratio=0.50,
            recent_turns_to_keep=4,
        )
    )
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=tts,
        bridge=bridge,
        settings_path=cfg.runtime_settings_path,
        compactor=compactor,
        quota_probe=quota_probe,
    )
    for idx in range(10):
        role = "user" if idx % 2 == 0 else "assistant"
        compactor.record_turn(
            role,
            f"Decision {idx}: keep server/lan_app.py authenticated and compress older context 50%.",
        )

    code = security.get_pairing_info()["code"]
    token = security.pair_device("127.0.0.1", code, "Pixel Phone")
    assert token is not None
    headers = {"Authorization": f"Bearer {token}"}

    lan_app = create_lan_app(cfg, security, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=lan_app, client=("127.0.0.1", 50000)),
        base_url="https://127.0.0.1",
    ) as client:
        # Unauthenticated calls must be rejected with 401.
        assert (await client.get("/api/v1/compaction")).status_code == 401
        assert (await client.post("/api/v1/compaction/run")).status_code == 401
        assert (await client.get("/api/v1/usage")).status_code == 401

        settings_resp = await client.get("/api/v1/settings", headers=headers)
        assert settings_resp.status_code == 200
        settings_json = settings_resp.json()
        assert settings_json["usage"]["sessionTurns"] == 10
        assert settings_json["usage"]["quota"]["available"] is True
        assert settings_json["usage"]["quota"]["lowestRemainingPercent"] == 88
        assert settings_json["compaction"]["contextFullnessPercent"] == 83

        usage_resp = await client.get("/api/v1/usage", headers=headers)
        assert usage_resp.status_code == 200
        assert usage_resp.json()["sessionTokensEst"] > 0

        run_resp = await client.post("/api/v1/compaction/run", headers=headers)
        assert run_resp.status_code == 200
        run_json = run_resp.json()
        assert run_json["compacted"] is True
        assert run_json["turnsSummarized"] == 6
        assert run_json["recentTurnsKept"] == 4
        assert run_json["usage"]["tokensSavedByCompactionEst"] > 0
        assert run_json["compaction"]["compactionCount"] == 1

    local_app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app),
        base_url="http://127.0.0.1",
    ) as client:
        local_usage = await client.get("/api/v1/usage")
        assert local_usage.status_code == 200
        assert local_usage.json()["compactionCount"] == 1
        assert local_usage.json()["quota"]["lowestRemainingPercent"] == 88

        status_resp = await client.get("/api/v1/status")
        assert status_resp.status_code == 200
        assert status_resp.json()["usage"]["sessionTurns"] == 10
        assert status_resp.json()["session"]["inputMode"] == INPUT_MODE_ALWAYS_LISTENING


@pytest.mark.asyncio
async def test_voice_session_push_to_talk_mode_and_always_listening_default() -> None:
    """Push-to-Talk ignores idle noise, captures on ptt_start/end, cancels cleanly, and keeps default."""

    class FakeWs:
        def __init__(self) -> None:
            self.frames: list[dict[str, object]] = []

        async def send_text(self, text: str) -> None:
            self.frames.append(json.loads(text))

        async def send_bytes(self, _data: bytes) -> None:
            return None

    class FakeStt:
        def __init__(self) -> None:
            self.calls: list[int] = []

        def transcribe_pcm16(self, pcm: bytes) -> str:
            self.calls.append(len(pcm))
            return "Check the build status."

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "piper"

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "piper",
                "active": {"engine": "piper", "voiceLabel": "Joe", "styleLabel": "Natural"},
            }

        async def synthesize_pcm_stream(self, _text: str):
            async def _gen():
                for _ in range(15):
                    yield bytes(4096)
                    await asyncio.sleep(0.01)

            return self.sample_rate, _gen()

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-ptt"

        def __init__(self) -> None:
            self.sent: list[str] = []

        def get_model_settings(self) -> dict[str, object]:
            return {"talkLabel": "Conversation Default", "codingLabel": "Auto"}

        async def send_user_utterance(self, text: str) -> dict[str, str]:
            self.sent.append(text)
            return {"status": "sent"}

    ws = FakeWs()
    stt = FakeStt()
    bridge = FakeBridge()
    hub = VoiceSessionHub(
        stt=stt,  # type: ignore[arg-type]
        tts=FakeTts(),  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        ambient_delay_s=5.0,
    )
    await hub.attach_websocket(ws, "Pixel Test")  # type: ignore[arg-type]

    # Default mode is always_listening.
    assert hub.get_status()["inputMode"] == INPUT_MODE_ALWAYS_LISTENING

    # Switch to push_to_talk: ambient speech frames while idle must never trigger VAD or STT.
    await hub.handle_control({"type": "input_mode", "mode": INPUT_MODE_PUSH_TO_TALK})
    assert hub.get_status()["inputMode"] == INPUT_MODE_PUSH_TO_TALK
    for idx in range(12):
        await hub.handle_audio_frame(_speech_frame(idx))
    assert hub._user_speaking is False
    assert stt.calls == []
    assert bridge.sent == []

    # Start AI speech, then press PTT: must cancel TTS immediately and enter user_speaking.
    await hub.speak_text("Here is a long reply that should stop when you hold push to talk.")
    await asyncio.sleep(0.06)
    assert hub._ai_speaking is True

    await hub.handle_control({"type": "ptt_start"})
    assert hub._ai_speaking is False
    assert hub._ptt_active is True
    assert hub._state == "user_speaking"
    # Activity guard must report busy while PTT is active.
    assert hub.check_activity_guard().busy is True

    for idx in range(10):
        await hub.handle_audio_frame(_speech_frame(idx))
    await hub.handle_control({"type": "ptt_end"})
    await asyncio.sleep(0.06)
    assert len(stt.calls) == 1
    assert bridge.sent == ["Check the build status."]
    assert hub._ptt_active is False

    # ptt_cancel must discard captured frames without invoking STT.
    await hub.handle_control({"type": "ptt_start"})
    for idx in range(8):
        await hub.handle_audio_frame(_speech_frame(idx))
    await hub.handle_control({"type": "ptt_cancel"})
    await asyncio.sleep(0.04)
    assert len(stt.calls) == 1
    assert hub._ptt_active is False
    assert hub._state == "listening"

    # Switching back to always_listening restores normal VAD mode.
    await hub.handle_control({"type": "input_mode", "mode": INPUT_MODE_ALWAYS_LISTENING})
    assert hub.get_status()["inputMode"] == INPUT_MODE_ALWAYS_LISTENING
    await hub.cancel_tts()
