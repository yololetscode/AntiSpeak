"""Unit tests for AntiSpeak security, VAD, speech sanitizer, and plugin contracts."""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import httpx
import numpy as np
import pytest

from server.antigravity_bridge import AntigravityBridge, _extract_error_detail
from server.config import (
    DEFAULT_PIPER_MODEL,
    DEFAULT_PIPER_MODELS_DIR,
    INPUT_FRAME_MS,
    INPUT_FRAME_SAMPLES,
    INPUT_SAMPLE_RATE,
    VAD_BARGE_IN_CONFIRM_MS,
    VAD_START_CONFIRM_MS,
    load_config,
)
from server.local_app import create_local_app
from server.security import (
    SecurityManager,
    ensure_tls_certificate,
    is_allowed_lan_ip,
)
from server.speech_text import sanitize_for_speech
from server.stt import WhisperTranscriber
from server.thinking_sound import (
    THINKING_MAX_AMPLITUDE,
    iter_thinking_chunks,
    synthesize_thinking_pulse,
)
from server.tts import SpeechSynthesizer
from server.vad import VoiceActivityDetector
from server.voice_catalog import (
    discover_installed_voices,
    load_voice_settings,
    resolve_voice_settings,
    save_voice_settings,
)
from server.voice_session import (
    AudioChunkPacer,
    VoiceSessionHub,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _pcm_frame(amplitude: float, samples: int = INPUT_FRAME_SAMPLES) -> bytes:
    """Create a constant-amplitude PCM16 mono frame."""
    value = int(max(-1.0, min(1.0, amplitude)) * 32767)
    arr = np.full(samples, value, dtype=np.int16)
    return arr.tobytes()


def _sine_pcm_frame(
    freq_hz: float,
    amplitude: float,
    frame_index: int = 0,
    samples: int = INPUT_FRAME_SAMPLES,
    sample_rate: int = INPUT_SAMPLE_RATE,
) -> bytes:
    """Create one phase-continuous PCM16 mono sine-wave frame."""
    start = frame_index * samples
    idx = np.arange(start, start + samples, dtype=np.float32)
    wave = np.sin(2.0 * np.pi * freq_hz * idx / float(sample_rate)) * amplitude
    return (np.clip(wave, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()


def test_lan_ip_filter() -> None:
    """Allow RFC1918 and loopback addresses while rejecting public IPs."""
    assert is_allowed_lan_ip("127.0.0.1") is True
    assert is_allowed_lan_ip("::1") is True
    assert is_allowed_lan_ip("192.168.1.42") is True
    assert is_allowed_lan_ip("::ffff:10.0.0.5") is True
    assert is_allowed_lan_ip("172.16.4.9") is True
    assert is_allowed_lan_ip("8.8.8.8") is False
    assert is_allowed_lan_ip("203.0.113.10") is False
    assert is_allowed_lan_ip(None) is False


def test_tls_cert_and_secret_permissions(tmp_path: Path) -> None:
    """Generated TLS key and device store must have 0600 permissions."""
    cert_path = tmp_path / "tls" / "cert.pem"
    key_path = tmp_path / "tls" / "key.pem"
    fp1 = ensure_tls_certificate(cert_path, key_path)
    fp2 = ensure_tls_certificate(cert_path, key_path)
    assert fp1 == fp2
    assert len(fp1.split(":")) == 32
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600


def test_pairing_code_single_use_and_rate_limit(tmp_path: Path) -> None:
    """Pairing codes are single-use, tokens are hashed, and brute force is rate-limited."""
    devices_path = tmp_path / "devices.json"
    hook_path = tmp_path / "hook.token"
    sec = SecurityManager(devices_path, hook_path)
    code = sec.get_pairing_info()["code"]

    token = sec.pair_device("192.168.1.10", code, "Pixel 9")
    assert token is not None
    assert sec.verify_bearer_token(token) is not None
    assert sec.verify_bearer_token("wrong-token") is None
    # Reusing the consumed code must fail.
    assert sec.pair_device("192.168.1.10", code, "Pixel 9") is None
    # Plaintext token must not exist on disk.
    assert token not in devices_path.read_text(encoding="utf-8")
    assert stat.S_IMODE(os.stat(devices_path).st_mode) == 0o600

    # Rate limit triggers after 5 total attempts per IP within the window.
    for _ in range(3):
        sec.pair_device("192.168.1.10", "000000", "Bad")
    with pytest.raises(PermissionError):
        sec.pair_device("192.168.1.10", "000000", "Bad")


def test_speech_sanitizer() -> None:
    """Markdown and code fences are turned into concise spoken text."""
    raw = "## Status\n**All good!** See [docs](https://example.com) and `main.py`.\n```py\nprint(1)\n```"
    cleaned = sanitize_for_speech(raw)
    assert "```" not in cleaned
    assert "https://example.com" not in cleaned
    assert "I included a code block in the chat." in cleaned
    assert "main.py" in cleaned


def test_vad_utterance_and_barge_in() -> None:
    """VAD detects sustained barge-in when AI is speaking and flushes after trailing silence."""
    vad = VoiceActivityDetector(
        min_speech_ms=60,
        end_silence_ms=80,
        start_confirm_ms=40,
        barge_in_confirm_ms=60,
    )
    quiet = _pcm_frame(0.0)

    ev_start = None
    for idx in range(3):
        ev = vad.process_frame(_sine_pcm_frame(400.0, 0.35, frame_index=idx), ai_speaking=True)
        if ev.kind == "speech_start":
            ev_start = ev
    assert ev_start is not None
    assert ev_start.kind == "speech_start"
    assert ev_start.barge_in is True

    for idx in range(3, 7):
        vad.process_frame(_sine_pcm_frame(400.0, 0.35, frame_index=idx), ai_speaking=False)

    final_ev = None
    for _ in range(6):
        ev = vad.process_frame(quiet, ai_speaking=False)
        if ev.kind == "utterance":
            final_ev = ev
            break
    assert final_ev is not None
    assert len(final_ev.audio_bytes) > 0


def test_vad_highpass_gates_low_frequency_rumble() -> None:
    """High-pass filter suppresses 60 Hz rumble while allowing 400 Hz speech-band audio."""
    rumble_vad = VoiceActivityDetector()
    for idx in range(25):
        ev = rumble_vad.process_frame(_sine_pcm_frame(60.0, 0.055, frame_index=idx))
        assert ev.kind == "none"

    speech_vad = VoiceActivityDetector()
    confirm_frames = math.ceil(VAD_START_CONFIRM_MS / INPUT_FRAME_MS)
    triggered = False
    for idx in range(confirm_frames + 2):
        ev = speech_vad.process_frame(_sine_pcm_frame(400.0, 0.055, frame_index=idx))
        if ev.kind == "speech_start":
            triggered = True
            assert ev.barge_in is False
            break
    assert triggered is True


def test_vad_barge_in_ignores_single_spike_requires_sustained_speech() -> None:
    """Single-frame spike during AI playback must not barge in, while sustained speech does."""
    vad = VoiceActivityDetector()
    quiet = _pcm_frame(0.0)

    # Single-frame loud spike followed by quiet must not interrupt AI playback.
    spike_ev = vad.process_frame(_sine_pcm_frame(400.0, 0.40, frame_index=0), ai_speaking=True)
    assert spike_ev.kind == "none"
    assert spike_ev.barge_in is False
    for _ in range(4):
        follow_ev = vad.process_frame(quiet, ai_speaking=True)
        assert follow_ev.kind == "none"
        assert follow_ev.barge_in is False

    # Sustained loud speech for barge-in confirmation duration triggers barge_in=True.
    required = math.ceil(VAD_BARGE_IN_CONFIRM_MS / INPUT_FRAME_MS)
    barge_ev = None
    for idx in range(required):
        ev = vad.process_frame(_sine_pcm_frame(400.0, 0.40, frame_index=idx + 10), ai_speaking=True)
        if idx < required - 1:
            assert ev.kind == "none"
        else:
            barge_ev = ev
    assert barge_ev is not None
    assert barge_ev.kind == "speech_start"
    assert barge_ev.barge_in is True


def test_vad_pause_tolerance_does_not_split_utterance() -> None:
    """An 800 ms mid-sentence pause must not prematurely end an utterance under defaults."""
    vad = VoiceActivityDetector()
    quiet = _pcm_frame(0.0)
    frame_idx = 0

    started = False
    for _ in range(15):
        ev = vad.process_frame(_sine_pcm_frame(400.0, 0.25, frame_index=frame_idx))
        frame_idx += 1
        if ev.kind == "speech_start":
            started = True
    assert started is True

    # 40 frames = 800 ms silence pause; must not emit utterance yet (timeout is 1400 ms).
    for _ in range(40):
        ev = vad.process_frame(quiet)
        assert ev.kind == "none"

    # Resume speaking for 300 ms, then wait out the full trailing silence.
    for _ in range(15):
        ev = vad.process_frame(_sine_pcm_frame(400.0, 0.25, frame_index=frame_idx))
        frame_idx += 1
        assert ev.kind == "none"

    utterance_ev = None
    for _ in range(80):
        ev = vad.process_frame(quiet)
        if ev.kind == "utterance":
            utterance_ev = ev
            break
    assert utterance_ev is not None
    assert len(utterance_ev.audio_bytes) > 0


def test_thinking_sound_produces_bounded_click_free_pcm16() -> None:
    """Thinking sound generator creates low-amplitude, zero-endpoint Hann-enveloped PCM16."""
    for rate in (22050, 24000):
        pulse = synthesize_thinking_pulse(sample_rate=rate, pulse_seconds=0.5)
        assert len(pulse) % 2 == 0
        samples = np.frombuffer(pulse, dtype=np.int16)
        assert samples.size == int(round(rate * 0.5))
        peak = int(np.max(np.abs(samples)))
        assert peak > 100
        assert peak <= int(THINKING_MAX_AMPLITUDE * 32767) + 1
        # Hann window starts and ends at exact zero to eliminate playback clicks.
        assert abs(int(samples[0])) == 0
        assert abs(int(samples[-1])) == 0

    chunks = list(iter_thinking_chunks(sample_rate=24000, duration_seconds=1.5, chunk_bytes=4096))
    assert len(chunks) > 0
    assert all(len(c) % 2 == 0 and len(c) <= 4096 for c in chunks)
    total_pcm = b"".join(chunks)
    assert len(total_pcm) == int(round(24000 * 1.5)) * 2
    all_samples = np.frombuffer(total_pcm, dtype=np.int16)
    assert int(np.max(np.abs(all_samples))) <= int(THINKING_MAX_AMPLITUDE * 32767) + 1
    assert abs(int(all_samples[-1])) == 0


def test_audio_chunk_pacer_enforces_prebuffer_and_realtime_lead() -> None:
    """AudioChunkPacer bursts pre-buffer immediately and paces overflow chunks cleanly."""
    now = 0.0
    pacer = AudioChunkPacer(sample_rate=24000, prebuffer_seconds=1.5, clock=lambda: now)
    one_second_bytes = 24000 * 2

    pacer.record_chunk(one_second_bytes)
    assert pacer.pending_sleep_seconds() == 0.0
    pacer.record_chunk(one_second_bytes)
    # 2.0 s sent at t=0.0 s with 1.5 s pre-buffer requires ~0.5 s pacing sleep.
    assert math.isclose(pacer.pending_sleep_seconds(), 0.5, abs_tol=1e-6)
    now = 0.5
    assert pacer.pending_sleep_seconds() == 0.0
    # After a long synthesis stall past drained audio, timeline rebases instead of bursting.
    now = 10.0
    pacer.record_chunk(one_second_bytes)
    pacer.record_chunk(one_second_bytes)
    assert math.isclose(pacer.pending_sleep_seconds(), 0.5, abs_tol=1e-6)


def test_reply_hook_contract() -> None:
    """Hook script must always emit '{}' on stdout, nothing on stderr, exit 0."""
    hook_script = PROJECT_ROOT / "plugin" / "scripts" / "reply_hook.py"
    result = subprocess.run(
        [sys.executable, str(hook_script)],
        input="{}",
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "{}"
    assert result.stderr == ""


def test_mcp_server_tools_list() -> None:
    """MCP server responds cleanly to initialize and tools/list over stdio."""
    mcp_script = PROJECT_ROOT / "plugin" / "scripts" / "mcp_server.py"
    requests = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )
    result = subprocess.run(
        [sys.executable, str(mcp_script)],
        input=requests,
        text=True,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 0
    lines = [json.loads(line) for line in result.stdout.strip().splitlines()]
    assert len(lines) == 2
    tool_names = {tool["name"] for tool in lines[1]["result"]["tools"]}
    assert tool_names == {"antispeak_status", "antispeak_attach", "antispeak_speak"}


@pytest.mark.asyncio
async def test_bridge_ingest_reply_requires_matching_conversation() -> None:
    """ingest_reply drops replies until attached and ignores mismatched conversations."""
    delivered: list[tuple[str, str]] = []

    async def on_reply(conv_id: str, text: str) -> None:
        delivered.append((conv_id, text))

    bridge = AntigravityBridge()
    bridge.set_reply_callback(on_reply)

    assert await bridge.ingest_reply("conv-a", 1, "Unattached reply") is False
    bridge.attach_conversation("conv-a")
    assert await bridge.ingest_reply("conv-b", 1, "Wrong conversation") is False
    assert await bridge.ingest_reply("conv-a", 1, "Expected reply") is True
    assert await bridge.ingest_reply("conv-a", 1, "Duplicate reply") is False
    assert delivered == [("conv-a", "Expected reply")]


@pytest.mark.asyncio
async def test_bridge_send_message_falls_back_from_as_user() -> None:
    """_send_message parses JSON stdout errors and retries without --as-user."""
    calls: list[list[str]] = []

    async def fake_run(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        if "--as-user" in args:
            return (
                1,
                json.dumps({"error": "--as-user can only be used by a sidecar"}),
                "",
            )
        return 0, "{}", ""

    bridge = AntigravityBridge()
    bridge._agentapi = "/fake/agentapi"
    bridge._run_agentapi = fake_run  # type: ignore[method-assign]

    res1 = await bridge._send_message("conv-1", "Hello")
    res2 = await bridge._send_message("conv-1", "Follow-up")
    assert res1["status"] == "sent"
    assert res2["status"] == "sent"
    assert len(calls) == 3
    assert "--as-user" in calls[0]
    assert "--as-user" not in calls[1]
    assert "--title=AntiSpeak Voice" in calls[1]
    assert "--as-user" not in calls[2]
    assert _extract_error_detail('{"error": "boom"}', "") == "boom"


def test_voice_catalog_discovery_and_persistence(tmp_path: Path) -> None:
    """Catalog discovers installed voices, rejects invalid IDs, and persists with 0600 mode."""
    installed = discover_installed_voices(DEFAULT_PIPER_MODELS_DIR)
    installed_ids = {voice.id for voice in installed}
    assert "en_US-lessac-medium" in installed_ids
    assert "en_GB-alan-medium" in installed_ids

    with pytest.raises(ValueError):
        resolve_voice_settings(installed, "../etc/passwd")

    resolved = resolve_voice_settings(
        installed, "en_GB-alan-medium", style_id="crisp", speed=1.99, expressiveness=0.05
    )
    assert resolved.speed == 1.40
    assert resolved.expressiveness == 0.20
    assert resolved.style_id == "custom"

    settings_path = tmp_path / "voice_settings.json"
    save_voice_settings(settings_path, resolved)
    assert stat.S_IMODE(os.stat(settings_path).st_mode) == 0o600
    loaded = load_voice_settings(settings_path, DEFAULT_PIPER_MODEL, DEFAULT_PIPER_MODELS_DIR)
    assert loaded == resolved


@pytest.mark.asyncio
async def test_tts_voice_switch_and_preview_wav(tmp_path: Path) -> None:
    """SpeechSynthesizer switches real Piper voices and generates non-mutating WAV previews."""
    settings_path = tmp_path / "voice_settings.json"
    tts = SpeechSynthesizer(
        DEFAULT_PIPER_MODEL,
        settings_path=settings_path,
        models_dir=DEFAULT_PIPER_MODELS_DIR,
    )
    updated = await tts.update_voice_settings("en_US-ryan-medium", style_id="crisp")
    assert updated["active"]["voiceId"] == "en_US-ryan-medium"
    assert updated["active"]["styleId"] == "crisp"

    wav_bytes = await tts.synthesize_preview_wav(
        text="Testing British voice preview.",
        voice_id="en_GB-alan-medium",
        style_id="calm",
        speed=0.90,
        expressiveness=0.45,
    )
    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes[8:12] == b"WAVE"
    assert len(wav_bytes) > 10000
    # Preview must not mutate the active persisted voice.
    assert tts.get_voice_state()["active"]["voiceId"] == "en_US-ryan-medium"


@pytest.mark.asyncio
async def test_local_api_voice_endpoints(tmp_path: Path) -> None:
    """Loopback API exposes GET/POST /api/v1/voice, WAV preview, and strict media-src CSP."""
    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge()
    stt = WhisperTranscriber(model_name="small")
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    hub = VoiceSessionHub(stt=stt, tts=tts, bridge=bridge)
    app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        get_resp = await client.get("/api/v1/voice")
        assert get_resp.status_code == 200
        assert "media-src 'self' blob:" in get_resp.headers["content-security-policy"]
        assert len(get_resp.json()["voices"]) >= 6

        bad_resp = await client.post("/api/v1/voice", json={"voiceId": "../not-a-voice"})
        assert bad_resp.status_code == 400

        post_resp = await client.post(
            "/api/v1/voice",
            json={"voiceId": "en_GB-cori-medium", "styleId": "expressive"},
        )
        assert post_resp.status_code == 200
        assert post_resp.json()["active"]["voiceId"] == "en_GB-cori-medium"
        assert post_resp.json()["active"]["styleId"] == "expressive"

        prev_resp = await client.post(
            "/api/v1/voice/preview",
            json={"text": "Preview check.", "voiceId": "en_US-amy-medium", "styleId": "natural"},
        )
        assert prev_resp.status_code == 200
        assert prev_resp.headers["content-type"] == "audio/wav"
        assert prev_resp.content[:4] == b"RIFF"


def test_runtime_settings_persistence_and_permissions(tmp_path: Path) -> None:
    """Runtime settings persist GPU preference with strict 0600 permissions."""
    from server.runtime_settings import (
        RuntimeSettings,
        load_runtime_settings,
        save_runtime_settings,
    )

    path = tmp_path / "runtime_settings.json"
    assert load_runtime_settings(path).gpu_acceleration is True

    save_runtime_settings(path, RuntimeSettings(gpu_acceleration=False))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert load_runtime_settings(path).gpu_acceleration is False


@pytest.mark.asyncio
async def test_tts_stream_cancellation_stops_worker(tmp_path: Path) -> None:
    """Cancelling a streaming TTS reply stops synthesis early without locking out future turns."""
    settings_path = tmp_path / "voice_settings.json"
    tts = SpeechSynthesizer(
        DEFAULT_PIPER_MODEL,
        settings_path=settings_path,
        models_dir=DEFAULT_PIPER_MODELS_DIR,
    )
    sample_rate, chunks = await tts.synthesize_pcm_stream(
        "Sentence one. Sentence two. Sentence three. Sentence four."
    )
    assert sample_rate == 22050
    first = await anext(chunks)
    assert len(first) > 0
    await chunks.aclose()

    wav = await tts.synthesize_preview_wav(text="Recovered after cancel.")
    assert wav[:4] == b"RIFF"


@pytest.mark.asyncio
async def test_kokoro_voice_discovery_and_preview(tmp_path: Path) -> None:
    """Catalog discovers Kokoro-82M HD voices and synthesizes valid WAV previews."""
    from server.config import DEFAULT_KOKORO_MODELS_DIR

    installed = discover_installed_voices(
        DEFAULT_PIPER_MODELS_DIR, kokoro_dir=DEFAULT_KOKORO_MODELS_DIR
    )
    installed_ids = {voice.id for voice in installed}
    assert "kokoro:af_heart" in installed_ids
    assert "kokoro:bm_george" in installed_ids
    assert "en_US-lessac-medium" in installed_ids

    tts = SpeechSynthesizer(
        DEFAULT_PIPER_MODEL,
        settings_path=tmp_path / "voice_settings.json",
        models_dir=DEFAULT_PIPER_MODELS_DIR,
        kokoro_models_dir=DEFAULT_KOKORO_MODELS_DIR,
    )
    wav = await tts.synthesize_preview_wav(
        text="Hello from Kokoro.", voice_id="kokoro:af_heart", style_id="natural"
    )
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"
    assert len(wav) > 10000


@pytest.mark.asyncio
async def test_gpu_settings_endpoints_local_and_lan(tmp_path: Path) -> None:
    """Local and Bearer-protected LAN settings endpoints toggle GPU preference cleanly."""
    from server.lan_app import create_lan_app

    class FakeStt:
        def __init__(self) -> None:
            self.enabled = True
            self.available = True
            self.device = "cuda"

        def get_acceleration_state(self) -> dict[str, object]:
            return {
                "gpuEnabled": self.enabled,
                "gpuAvailable": self.available,
                "whisperDevice": self.device,
            }

        def set_gpu_enabled(self, enabled: bool) -> dict[str, object]:
            self.enabled = bool(enabled)
            self.device = "cuda" if self.enabled else "cpu"
            return self.get_acceleration_state()

    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge()
    stt = FakeStt()
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    hub = VoiceSessionHub(stt=stt, tts=tts, bridge=bridge)  # type: ignore[arg-type]

    local_app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1"
    ) as client:
        resp = await client.get("/api/v1/settings")
        assert resp.status_code == 200
        assert resp.json()["gpuEnabled"] is True
        post = await client.post("/api/v1/settings", json={"gpuAcceleration": False})
        assert post.status_code == 200
        assert post.json()["whisperDevice"] == "cpu"

    code = security.get_pairing_info()["code"]
    token = security.pair_device("127.0.0.1", code, "Test Phone")
    assert token is not None
    lan_app = create_lan_app(cfg, security, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=lan_app, client=("127.0.0.1", 50000)),
        base_url="https://127.0.0.1",
    ) as client:
        unauth = await client.get("/api/v1/settings")
        assert unauth.status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        authed = await client.post(
            "/api/v1/settings", json={"gpuAcceleration": True}, headers=headers
        )
        assert authed.status_code == 200
        assert authed.json()["gpuEnabled"] is True
        assert authed.json()["whisperDevice"] == "cuda"


@pytest.mark.asyncio
async def test_voice_session_ambient_thinking_silent_eta_and_clean_cancel() -> None:
    """VoiceSessionHub streams ambient thinking without canned speech and requests ETA silently."""

    class FakeWebSocket:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []
            self.binary_chunks: list[bytes] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, data: bytes) -> None:
            self.binary_chunks.append(data)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return None

    class FakeStt:
        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return "Check the deployment status."

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        def __init__(self) -> None:
            self.sample_rate = 24000
            self.engine = "kokoro"
            self.spoken_texts: list[str] = []

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "kokoro",
                "active": {"engine": "kokoro", "voiceLabel": "Heart", "styleLabel": "Natural"},
            }

        async def synthesize_pcm_stream(self, text: str):
            self.spoken_texts.append(text)

            async def _gen():
                # 40 ms of silent PCM16 at 24 kHz keeps the test fast and deterministic.
                yield bytes(int(24000 * 0.04) * 2)

            return self.sample_rate, _gen()

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-test"

        def __init__(self) -> None:
            self.eta_requests = 0

        async def send_user_utterance(self, _text: str) -> dict[str, str]:
            return {"status": "sent"}

        async def request_time_estimate(self) -> bool:
            self.eta_requests += 1
            return True

    ws = FakeWebSocket()
    tts = FakeTts()
    bridge = FakeBridge()
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=tts,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        ambient_delay_s=0.05,
        eta_request_delay_s=0.22,
        estimate_wait_s=0.50,
        max_thinking_s=2.0,
        tts_prebuffer_s=0.05,
        thinking_prebuffer_s=0.03,
    )
    await hub.attach_websocket(ws, "Pixel Test")  # type: ignore[arg-type]

    # Fast reply arriving before ambient_delay_s must not trigger any filler speech or ambient pulse.
    await hub._process_utterance(b"\x01\x00" * 320)
    await asyncio.sleep(0.01)
    await hub.speak_text("Quick direct answer.")
    assert hub._tts_task is not None
    await hub._tts_task
    assert tts.spoken_texts == ["Quick direct answer."]
    assert len(ws.binary_chunks) == 1
    tts.spoken_texts.clear()
    ws.binary_chunks.clear()
    ws.json_frames.clear()
    hub._history.clear()

    await hub._process_utterance(b"\x01\x00" * 320)
    # Wait past eta_request_delay_s: must stream ambient sound and silently request ETA with zero canned speech.
    await asyncio.sleep(0.35)

    assert tts.spoken_texts == []
    assert bridge.eta_requests == 1
    # State must stay in thinking throughout ambient sound and silent ETA prompt.
    states_before_reply = [f["state"] for f in ws.json_frames if f.get("type") == "state"]
    assert "thinking" in states_before_reply
    assert "ai_speaking" not in states_before_reply
    # Only the real user turn may appear in transcript history (zero filler pollution).
    assert [entry["role"] for entry in hub._history] == ["user"]
    assert len(ws.binary_chunks) >= 2

    # Real reply arrives: cancels thinking loop, emits tts_cancel if audio active, speaks natural reply first.
    await hub.speak_text("Deployment is healthy and running.")
    assert hub._tts_task is not None
    await hub._tts_task
    await asyncio.sleep(0.20)
    # Confirm no stray canned phrases fired before or after the real reply took over.
    assert tts.spoken_texts == ["Deployment is healthy and running."]
    assert [(e["role"], e["text"]) for e in hub._history] == [
        ("user", "Check the deployment status."),
        ("assistant", "Deployment is healthy and running."),
    ]
    assert any(f.get("type") == "tts_cancel" for f in ws.json_frames)

    # Verify mute immediately cancels an active thinking loop and emits tts_cancel.
    ws.json_frames.clear()
    await hub._process_utterance(b"\x01\x00" * 320)
    await asyncio.sleep(0.08)
    await hub.handle_control({"type": "mute", "muted": True})
    count_after_mute = len(tts.spoken_texts)
    await asyncio.sleep(0.20)
    assert len(tts.spoken_texts) == count_after_mute
    assert hub._state == "muted"
    assert any(f.get("type") == "tts_cancel" for f in ws.json_frames)

    # Verify disconnect cleanly cancels an active thinking loop without lingering tasks.
    await hub.handle_control({"type": "mute", "muted": False})
    await hub._process_utterance(b"\x01\x00" * 320)
    await asyncio.sleep(0.08)
    await hub.detach_websocket(ws)  # type: ignore[arg-type]
    count_after_detach = len(tts.spoken_texts)
    await asyncio.sleep(0.20)
    assert len(tts.spoken_texts) == count_after_detach
    assert hub._state == "idle"


@pytest.mark.asyncio
async def test_voice_session_paces_long_tts_stream() -> None:
    """_stream_tts paces long audio streams instead of bursting all chunks immediately."""

    class FakeWebSocket:
        def __init__(self) -> None:
            self.chunk_times: list[float] = []

        async def send_text(self, _text: str) -> None:
            return None

        async def send_bytes(self, _data: bytes) -> None:
            self.chunk_times.append(time.monotonic())

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        async def synthesize_pcm_stream(self, _text: str):
            async def _gen():
                # Emit 6 chunks of ~85 ms each (~0.51 s total audio).
                for _ in range(6):
                    yield bytes(4096)

            return self.sample_rate, _gen()

    class FakeBridge:
        mode = "standalone"
        conversation_id = None

    ws = FakeWebSocket()
    hub = VoiceSessionHub(
        stt=object(),  # type: ignore[arg-type]
        tts=FakeTts(),  # type: ignore[arg-type]
        bridge=FakeBridge(),  # type: ignore[arg-type]
        tts_prebuffer_s=0.10,
    )
    await hub.attach_websocket(ws, "Pixel Test")  # type: ignore[arg-type]

    t0 = time.monotonic()
    await hub.speak_text("Testing smooth chunk pacing.")
    assert hub._tts_task is not None
    await hub._tts_task
    elapsed = time.monotonic() - t0

    assert len(ws.chunk_times) == 6
    send_span = ws.chunk_times[-1] - ws.chunk_times[0]
    # ~0.51 s of audio with 0.10 s pre-buffer must take ~0.35-0.41 s to transmit, not 0 s.
    assert send_span >= 0.30
    assert elapsed >= 0.45


@pytest.mark.asyncio
async def test_live_agent_eta_checkin_resumes_ambient_without_canned_speech() -> None:
    """Live agent antispeak_speak with keep_thinking resumes ambient audio and silently asks ETA."""

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        def __init__(self) -> None:
            self.spoken_texts: list[str] = []

        async def synthesize_pcm_stream(self, text: str):
            self.spoken_texts.append(text)

            async def _gen():
                yield bytes(int(24000 * 0.04) * 2)

            return self.sample_rate, _gen()

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-test"

        def __init__(self) -> None:
            self.eta_requests = 0

        async def request_time_estimate(self) -> bool:
            self.eta_requests += 1
            return True

    class FakeWebSocket:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []
            self.binary_chunks: list[bytes] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, data: bytes) -> None:
            self.binary_chunks.append(data)

    tts = FakeTts()
    bridge = FakeBridge()
    hub = VoiceSessionHub(
        stt=object(),  # type: ignore[arg-type]
        tts=tts,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        ambient_delay_s=0.0,
        eta_request_delay_s=0.20,
        estimate_wait_s=0.20,
        tts_prebuffer_s=0.02,
        thinking_prebuffer_s=0.02,
    )
    ws = FakeWebSocket()
    await hub.attach_websocket(ws, "Pixel Test")  # type: ignore[arg-type]
    await hub.speak_text(
        "Sure, let me take care of that — about 20 seconds.",
        resume_thinking=True,
        next_checkin_s=0.10,
    )
    assert hub._tts_task is not None
    await hub._tts_task
    await asyncio.sleep(0.18)
    assert hub._state == "thinking"
    assert len(ws.binary_chunks) >= 2
    assert bridge.eta_requests == 1
    # Only the live agent's natural message may be spoken — zero canned ETA filler speech.
    assert tts.spoken_texts == ["Sure, let me take care of that — about 20 seconds."]
    await hub.cancel_tts()


@pytest.mark.asyncio
async def test_first_turn_new_conversation_and_greeting_emit_no_canned_ack() -> None:
    """First spoken output on a brand-new conversation or greeting is always the natural reply."""

    class FakeWebSocket:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []
            self.binary_chunks: list[bytes] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, data: bytes) -> None:
            self.binary_chunks.append(data)

    class FakeStt:
        def __init__(self, transcript: str) -> None:
            self._transcript = transcript

        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return self._transcript

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        def __init__(self) -> None:
            self.spoken_texts: list[str] = []

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "kokoro",
                "active": {"engine": "kokoro", "voiceLabel": "Heart", "styleLabel": "Natural"},
            }

        async def synthesize_pcm_stream(self, text: str):
            self.spoken_texts.append(text)

            async def _gen():
                yield bytes(int(24000 * 0.04) * 2)

            return self.sample_rate, _gen()

    class NewConversationBridge:
        mode = "agentapi"

        def __init__(self) -> None:
            self.conversation_id: str | None = None
            self.eta_requests = 0

        async def send_user_utterance(self, _text: str) -> dict[str, str]:
            self.conversation_id = "conv-brand-new"
            return {"status": "sent", "conversationId": self.conversation_id}

        async def request_time_estimate(self) -> bool:
            self.eta_requests += 1
            return True

    # 1. Brand-new conversation opened with a task request: ambient pulse only, zero canned ack.
    ws_task = FakeWebSocket()
    tts_task = FakeTts()
    bridge_task = NewConversationBridge()
    hub_task = VoiceSessionHub(
        stt=FakeStt("Can you update AntiSpeak and run the tests?"),  # type: ignore[arg-type]
        tts=tts_task,  # type: ignore[arg-type]
        bridge=bridge_task,  # type: ignore[arg-type]
        ambient_delay_s=0.03,
        eta_request_delay_s=0.50,
        estimate_wait_s=0.20,
        max_thinking_s=2.0,
        tts_prebuffer_s=0.02,
        thinking_prebuffer_s=0.02,
    )
    await hub_task.attach_websocket(ws_task, "Pixel Test")  # type: ignore[arg-type]
    await hub_task._process_utterance(b"\x01\x00" * 320)
    await asyncio.sleep(0.15)
    assert tts_task.spoken_texts == []
    assert len(ws_task.binary_chunks) >= 1
    assert bridge_task.eta_requests == 0

    await hub_task.speak_text("Sure, let me take care of that for you.")
    assert hub_task._tts_task is not None
    await hub_task._tts_task
    assert tts_task.spoken_texts == ["Sure, let me take care of that for you."]

    # 2. Brand-new conversation opened with a greeting: ambient pulse only, zero canned ack or ETA.
    ws_greet = FakeWebSocket()
    tts_greet = FakeTts()
    bridge_greet = NewConversationBridge()
    hub_greet = VoiceSessionHub(
        stt=FakeStt("Hey Gemini, are you there?"),  # type: ignore[arg-type]
        tts=tts_greet,  # type: ignore[arg-type]
        bridge=bridge_greet,  # type: ignore[arg-type]
        ambient_delay_s=0.03,
        eta_request_delay_s=0.08,
        estimate_wait_s=0.20,
        max_thinking_s=2.0,
        tts_prebuffer_s=0.02,
        thinking_prebuffer_s=0.02,
    )
    await hub_greet.attach_websocket(ws_greet, "Pixel Test")  # type: ignore[arg-type]
    await hub_greet._process_utterance(b"\x01\x00" * 320)
    await asyncio.sleep(0.15)
    assert tts_greet.spoken_texts == []
    assert bridge_greet.eta_requests == 0
    assert len(ws_greet.binary_chunks) >= 1

    await hub_greet.speak_text("Hey! I'm right here, what are we working on?")
    assert hub_greet._tts_task is not None
    await hub_greet._tts_task
    assert tts_greet.spoken_texts == ["Hey! I'm right here, what are we working on?"]


def test_turn_ending_heuristics_and_merge() -> None:
    """Heuristics hold mid-thought trail-offs without delaying complete phrases."""
    from server.turn_ending import is_incomplete_utterance, merge_utterance_parts

    assert is_incomplete_utterance("Um, how about this? Uh, can you...") is True
    assert is_incomplete_utterance("Hey can you") is True
    assert is_incomplete_utterance("I want to check the") is True
    assert is_incomplete_utterance("And also,") is True
    assert is_incomplete_utterance("Well um") is True
    assert is_incomplete_utterance("I think so.") is False
    assert is_incomplete_utterance("I guess so.") is False
    assert is_incomplete_utterance("Okay, thanks.") is False
    assert is_incomplete_utterance("Good work.") is False
    assert is_incomplete_utterance("What do you think?") is False
    assert is_incomplete_utterance("   ") is False

    merged = merge_utterance_parts(
        ["Um, how about this? Uh, can you...", "give me something lightweight?"]
    )
    assert merged == "Um, how about this? Uh, can you give me something lightweight?"
    assert merge_utterance_parts(["", "  "]) == ""


@pytest.mark.asyncio
async def test_voice_session_adaptive_turn_ending_merges_continuation() -> None:
    """Incomplete fragment waits for continuation and dispatches one merged turn."""

    class FakeWebSocket:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, _data: bytes) -> None:
            return None

    class FakeStt:
        def __init__(self, items: list[str]) -> None:
            self._items = list(items)

        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return self._items.pop(0)

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "kokoro",
                "active": {"engine": "kokoro", "voiceLabel": "Heart", "styleLabel": "Natural"},
            }

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-test"

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_user_utterance(self, text: str) -> dict[str, str]:
            self.sent.append(text)
            return {"status": "sent"}

    ws = FakeWebSocket()
    bridge = FakeBridge()
    stt = FakeStt(["Um, how about this? Uh, can you...", "tell me the weather?"])
    hub = VoiceSessionHub(
        stt=stt,  # type: ignore[arg-type]
        tts=FakeTts(),  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        ambient_delay_s=5.0,
        continuation_grace_s=0.35,
    )
    await hub.attach_websocket(ws, "Test Phone")  # type: ignore[arg-type]

    await hub._process_utterance(b"\x01\x00" * 320)
    assert bridge.sent == []
    assert hub._state == "listening"
    assert len(hub._pending_parts) == 1

    await asyncio.sleep(0.05)
    await hub._process_utterance(b"\x01\x00" * 320)
    assert bridge.sent == ["Um, how about this? Uh, can you tell me the weather?"]
    assert [(e["role"], e["text"]) for e in hub._history] == [
        ("user", "Um, how about this? Uh, can you tell me the weather?")
    ]
    await hub.cancel_tts()


@pytest.mark.asyncio
async def test_voice_session_continuation_grace_expires_and_dispatches() -> None:
    """Incomplete utterance auto-dispatches once the continuation grace window elapses."""

    class FakeWebSocket:
        async def send_text(self, _text: str) -> None:
            return None

        async def send_bytes(self, _data: bytes) -> None:
            return None

    class FakeStt:
        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return "Uh, can you..."

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "kokoro",
                "active": {"engine": "kokoro", "voiceLabel": "Heart", "styleLabel": "Natural"},
            }

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-test"

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_user_utterance(self, text: str) -> dict[str, str]:
            self.sent.append(text)
            return {"status": "sent"}

    bridge = FakeBridge()
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=FakeTts(),  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        ambient_delay_s=5.0,
        continuation_grace_s=0.08,
    )
    await hub.attach_websocket(FakeWebSocket(), "Test Phone")  # type: ignore[arg-type]

    await hub._process_utterance(b"\x01\x00" * 320)
    assert bridge.sent == []
    await asyncio.sleep(0.16)
    assert bridge.sent == ["Uh, can you..."]
    await hub.cancel_tts()


@pytest.mark.asyncio
async def test_voice_session_merge_on_barge_in_and_no_talk_over() -> None:
    """Speaking during STT holds fragment for merge, blocks talk-over, and mute clears state."""

    class FakeWebSocket:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, _data: bytes) -> None:
            return None

    class FakeStt:
        def __init__(self, items: list[str]) -> None:
            self._items = list(items)

        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return self._items.pop(0)

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "kokoro",
                "active": {"engine": "kokoro", "voiceLabel": "Heart", "styleLabel": "Natural"},
            }

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-test"

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send_user_utterance(self, text: str) -> dict[str, str]:
            self.sent.append(text)
            return {"status": "sent"}

    ws = FakeWebSocket()
    bridge = FakeBridge()
    hub = VoiceSessionHub(
        stt=FakeStt(["First part", "second part", "Pending fragment"]),  # type: ignore[arg-type]
        tts=FakeTts(),  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        ambient_delay_s=5.0,
        continuation_grace_s=0.35,
    )
    await hub.attach_websocket(ws, "Test Phone")  # type: ignore[arg-type]

    # Simulate user resuming speech while the first utterance is transcribing.
    hub._user_speaking = True
    await hub._process_utterance(b"\x01\x00" * 320)
    assert bridge.sent == []
    assert hub._pending_parts == ["First part"]

    # Incoming assistant reply must not talk over an actively speaking user.
    await hub.speak_text("Should be suppressed while speaking.")
    assert not any(e["role"] == "assistant" for e in hub._history)

    hub._user_speaking = False
    await hub._process_utterance(b"\x01\x00" * 320)
    assert bridge.sent == ["First part second part"]

    # Mute must clear any buffered continuation parts.
    hub._user_speaking = True
    await hub._process_utterance(b"\x01\x00" * 320)
    assert len(hub._pending_parts) == 1
    await hub.handle_control({"type": "mute", "muted": True})
    assert hub._pending_parts == []
    assert hub._user_speaking is False
    await hub.cancel_tts()


@pytest.mark.asyncio
async def test_apk_update_endpoints_and_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """LAN APK endpoints enforce Bearer auth and local push sends apk_update frame."""
    import hashlib
    from server.lan_app import create_lan_app

    fake_apk = tmp_path / "AntiSpeak.apk"
    apk_bytes = b"PK\x03\x04fake-antispeak-apk-payload"
    fake_apk.write_bytes(apk_bytes)
    expected_sha = hashlib.sha256(apk_bytes).hexdigest()

    fake_manifest = tmp_path / "apk_manifest.json"
    fake_manifest.write_text(json.dumps({"versionCode": 2, "versionName": "1.1.0"}))

    monkeypatch.setattr("server.config.DEFAULT_APK_PATH", fake_apk)
    monkeypatch.setattr("server.config.DEFAULT_APK_MANIFEST_PATH", fake_manifest)

    class FakeWs:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, _data: bytes) -> None:
            return None

    class FakeStt:
        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge()
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    hub = VoiceSessionHub(stt=FakeStt(), tts=tts, bridge=bridge)  # type: ignore[arg-type]
    ws = FakeWs()
    await hub.attach_websocket(ws, "Test Phone")  # type: ignore[arg-type]

    code = security.get_pairing_info()["code"]
    token = security.pair_device("127.0.0.1", code, "Test Phone")
    assert token is not None
    lan_app = create_lan_app(cfg, security, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=lan_app, client=("127.0.0.1", 50000)),
        base_url="https://127.0.0.1",
    ) as client:
        assert (await client.get("/api/v1/apk/info")).status_code == 401
        assert (await client.get("/api/v1/apk/download")).status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        info = await client.get("/api/v1/apk/info", headers=headers)
        assert info.status_code == 200
        assert info.json()["versionCode"] == 2
        assert info.json()["versionName"] == "1.1.0"
        assert info.json()["sha256"] == expected_sha
        dl = await client.get("/api/v1/apk/download", headers=headers)
        assert dl.status_code == 200
        assert dl.headers["x-apk-sha256"] == expected_sha
        assert dl.content == apk_bytes

    local_app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1"
    ) as client:
        pushed = await client.post("/api/v1/apk/push")
        assert pushed.status_code == 200
        assert pushed.json()["pushed"] is True

    update_frames = [f for f in ws.json_frames if f.get("type") == "apk_update"]
    assert len(update_frames) == 1
    assert update_frames[0]["versionCode"] == 2
    assert update_frames[0]["sha256"] == expected_sha


def test_conversational_skip_and_eta_parsing() -> None:
    """Short greetings/thanks/acknowledgements skip ETA prompts and ETAs parse cleanly."""
    from server.turn_ending import (
        is_conversational_utterance,
        parse_eta_seconds,
        should_skip_verbal_ack,
    )

    for phrase in (
        "Hello",
        "Hey Gemini",
        "Hey Gemini, are you there?",
        "Thank you",
        "Okay, thanks a lot.",
        "I understand.",
        "Got it, sounds good.",
        "Makes sense.",
        "Good morning!",
    ):
        assert is_conversational_utterance(phrase) is True, phrase
        assert should_skip_verbal_ack(phrase) is True, phrase

    for task in (
        "Hello, can you check the deployment status?",
        "Thanks, now build the APK.",
        "Run the unit tests please.",
        "What is the weather in Chicago?",
    ):
        assert is_conversational_utterance(task) is False, task
        assert should_skip_verbal_ack(task) is False, task

    assert parse_eta_seconds("I'll check back in 20 seconds.") == 20.0
    assert parse_eta_seconds("About 1.5 minutes left.") == 90.0
    assert parse_eta_seconds("Should be 2 seconds.") == 5.0
    assert parse_eta_seconds("Probably 10 minutes.") == 120.0
    assert parse_eta_seconds("Still working on it.") is None


@pytest.mark.asyncio
async def test_conversational_turn_uses_ambient_only_without_verbal_ack() -> None:
    """Greetings and acknowledgements play only ambient thinking sound, never verbal fillers."""

    class FakeWs:
        def __init__(self) -> None:
            self.json_frames: list[dict[str, object]] = []
            self.binary_chunks: list[bytes] = []

        async def send_text(self, text: str) -> None:
            self.json_frames.append(json.loads(text))

        async def send_bytes(self, data: bytes) -> None:
            self.binary_chunks.append(data)

    class FakeStt:
        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return "Thank you, I understand."

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class FakeTts:
        sample_rate = 24000
        engine = "kokoro"

        def __init__(self) -> None:
            self.spoken_texts: list[str] = []

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "kokoro",
                "active": {"engine": "kokoro", "voiceLabel": "Heart", "styleLabel": "Natural"},
            }

        async def synthesize_pcm_stream(self, text: str):
            self.spoken_texts.append(text)

            async def _gen():
                yield bytes(int(24000 * 0.04) * 2)

            return self.sample_rate, _gen()

    class FakeBridge:
        mode = "agentapi"
        conversation_id = "conv-test"

        async def send_user_utterance(self, _text: str) -> dict[str, str]:
            return {"status": "sent"}

        async def request_time_estimate(self) -> bool:
            raise AssertionError("Should not request ETA for conversational turn")

    ws = FakeWs()
    tts = FakeTts()
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=tts,  # type: ignore[arg-type]
        bridge=FakeBridge(),  # type: ignore[arg-type]
        ambient_delay_s=0.02,
        eta_request_delay_s=0.08,
        estimate_wait_s=0.10,
        max_thinking_s=1.0,
        thinking_prebuffer_s=0.02,
    )
    await hub.attach_websocket(ws, "Test Phone")  # type: ignore[arg-type]
    await hub._process_utterance(b"\x01\x00" * 320)
    await asyncio.sleep(0.22)
    assert tts.spoken_texts == []
    assert len(ws.binary_chunks) >= 1
    await hub.cancel_tts()


@pytest.mark.asyncio
async def test_internal_speak_accepts_checkin_after_seconds(tmp_path: Path) -> None:
    """POST /internal/speak accepts checkinAfterSeconds and schedules custom ETA wait."""

    class FakeStt:
        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge()
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    hub = VoiceSessionHub(stt=FakeStt(), tts=tts, bridge=bridge)  # type: ignore[arg-type]
    local_app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1"
    ) as client:
        resp = await client.post(
            "/internal/speak",
            json={
                "text": "I'll check back in 15 seconds.",
                "keepThinking": True,
                "checkinAfterSeconds": 15.0,
            },
            headers={"X-AntiSpeak-Hook-Token": security.hook_token},
        )
        assert resp.status_code == 200
        assert resp.json()["spoken"] is True

    assert hub._resolve_custom_wait("I'll check back in 15 seconds.", True, None) == 15.0
    assert hub._resolve_custom_wait("Working.", True, 0.25) == 0.25
    assert hub._resolve_custom_wait("Done.", False, 15.0) is None


def test_vad_barge_in_tolerates_consonant_dips_room_noise_and_short_bursts() -> None:
    """Barge-in bridges brief syllable dips, stays reachable in room noise, and cancels short bursts."""
    vad = VoiceActivityDetector()
    quiet = _pcm_frame(0.0)
    # Simulate modest room ambient noise (e.g., quiet PC fan/AC).
    vad._noise_floor = 0.012

    # Speak two short syllables (60 ms each) separated by a 40 ms consonant dip at normal volume.
    events = []
    for idx in range(3):
        events.append(vad.process_frame(_sine_pcm_frame(400.0, 0.095, frame_index=idx), ai_speaking=True))
    for _ in range(2):
        events.append(vad.process_frame(quiet, ai_speaking=True))
    for idx in range(3, 6):
        events.append(vad.process_frame(_sine_pcm_frame(400.0, 0.095, frame_index=idx), ai_speaking=True))

    barge_starts = [ev for ev in events if ev.kind == "speech_start"]
    assert len(barge_starts) == 1
    assert barge_starts[0].barge_in is True

    # Short speech burst below min_speech_ms must emit speech_cancelled instead of hanging.
    short_vad = VoiceActivityDetector(start_confirm_ms=60, min_speech_ms=220, end_silence_ms=80)
    started = False
    for idx in range(4):
        ev = short_vad.process_frame(_sine_pcm_frame(400.0, 0.12, frame_index=idx), ai_speaking=False)
        if ev.kind == "speech_start":
            started = True
    assert started is True

    cancelled = False
    for _ in range(6):
        ev = short_vad.process_frame(quiet, ai_speaking=False)
        if ev.kind == "speech_cancelled":
            cancelled = True
            break
    assert cancelled is True


@pytest.mark.asyncio
async def test_voice_session_voice_barge_in_tap_barge_in_and_short_burst_recovery() -> None:
    """Voice and tap barge-in cancel paced TTS immediately without stale chunks or stuck state."""

    class RecordingWs:
        def __init__(self) -> None:
            self.events: list[tuple[str, object]] = []

        async def send_text(self, text: str) -> None:
            self.events.append(("json", json.loads(text)))

        async def send_bytes(self, data: bytes) -> None:
            self.events.append(("bytes", len(data)))

    class FakeStt:
        def transcribe_pcm16(self, _pcm: bytes) -> str:
            return "Stop and tell me the status."

        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

    class SlowPacedTts:
        sample_rate = 24000
        engine = "piper"

        def get_voice_state(self) -> dict[str, object]:
            return {
                "engine": "piper",
                "active": {"engine": "piper", "voiceLabel": "Joe", "styleLabel": "Natural"},
            }

        async def synthesize_pcm_stream(self, _text: str):
            async def _gen():
                # Emit 20 chunks (~1.7 s total audio) so TTS remains actively speaking.
                for _ in range(20):
                    yield bytes(4096)
                    await asyncio.sleep(0.01)

            return self.sample_rate, _gen()

    class FakeBridge:
        mode = "standalone"
        conversation_id = None

        async def send_user_utterance(self, _text: str) -> dict[str, str]:
            return {"status": "standalone"}

    ws = RecordingWs()
    hub = VoiceSessionHub(
        stt=FakeStt(),  # type: ignore[arg-type]
        tts=SlowPacedTts(),  # type: ignore[arg-type]
        bridge=FakeBridge(),  # type: ignore[arg-type]
        tts_prebuffer_s=0.10,
    )
    await hub.attach_websocket(ws, "Samsung Test")  # type: ignore[arg-type]

    # 1. Start a long paced TTS response and interrupt it with realistic voice (with a 40 ms dip).
    await hub.speak_text("Here is a long response that the user wants to interrupt.")
    await asyncio.sleep(0.08)
    assert hub._ai_speaking is True
    assert hub._state == "ai_speaking"

    quiet = _pcm_frame(0.0)
    for idx in range(3):
        await hub.handle_audio_frame(_sine_pcm_frame(400.0, 0.11, frame_index=idx))
    for _ in range(2):
        await hub.handle_audio_frame(quiet)
    for idx in range(3, 6):
        await hub.handle_audio_frame(_sine_pcm_frame(400.0, 0.11, frame_index=idx))

    assert hub._ai_speaking is False
    assert hub._user_speaking is True
    assert hub._state == "user_speaking"

    cancel_idx = next(
        i
        for i, (kind, payload) in enumerate(ws.events)
        if kind == "json" and isinstance(payload, dict) and payload.get("type") == "tts_cancel"
    )
    # Wait briefly to ensure no stale PCM bytes leak after tts_cancel.
    await asyncio.sleep(0.08)
    trailing_bytes = [ev for ev in ws.events[cancel_idx + 1 :] if ev[0] == "bytes"]
    assert trailing_bytes == []

    # 2. Short burst (< min_speech_ms) followed by trailing silence must recover to listening
    #    so subsequent assistant replies are not suppressed.
    for _ in range(75):
        await hub.handle_audio_frame(quiet)
    assert hub._user_speaking is False
    assert hub._state == "listening"

    # 3. Verify tap-to-barge-in control frame interrupts active TTS cleanly.
    ws.events.clear()
    await hub.speak_text("Another long reply that will be cancelled by tapping the ribbon.")
    await asyncio.sleep(0.08)
    assert hub._ai_speaking is True
    await hub.handle_control({"type": "barge_in"})
    assert hub._ai_speaking is False
    assert hub._state == "listening"
    assert any(
        kind == "json" and isinstance(payload, dict) and payload.get("type") == "tts_cancel"
        for kind, payload in ws.events
    )



def test_antigravity_model_catalog_and_runtime_merge(tmp_path: Path) -> None:
    """Model catalog resolves talk flags/subagent strings and preserves GPU settings on update."""
    from server.antigravity_models import (
        resolve_coding_subagent_model,
        resolve_talk_model_flag,
    )
    from server.runtime_settings import (
        load_runtime_settings,
        update_runtime_settings,
    )

    assert resolve_talk_model_flag("default", "high") is None
    assert resolve_talk_model_flag("flash_lite", "high") == "flash_lite"
    assert resolve_talk_model_flag("gemini-helium", "low") == "gemini-helium-low"
    assert resolve_talk_model_flag("gemini-4-carbon", "xhigh") == "gemini-4-carbon-medium"

    assert resolve_coding_subagent_model("default", "high") is None
    assert resolve_coding_subagent_model("orchestrator-neon", "high") == "Orchestrator (Neon)"
    assert resolve_coding_subagent_model("gemini-neon", "xhigh") == "Gemini Neon (XHigh)"

    settings_path = tmp_path / "runtime_settings.json"
    update_runtime_settings(settings_path, gpu_acceleration=False)
    merged = update_runtime_settings(
        settings_path,
        talk_model="gemini-helium",
        talk_effort="low",
        coding_model="orchestrator-neon",
        coding_effort="",
    )
    assert merged.gpu_acceleration is False
    assert merged.talk_model == "gemini-helium"
    assert merged.talk_effort == "low"
    assert merged.coding_model == "orchestrator-neon"
    reloaded = load_runtime_settings(settings_path)
    assert reloaded == merged


@pytest.mark.asyncio
async def test_antigravity_bridge_applies_talk_model_and_coding_delegation(tmp_path: Path) -> None:
    """Bridge passes --model to agentapi and announces coding subagent overrides only on change."""
    settings_path = tmp_path / "runtime_settings.json"
    bridge = AntigravityBridge(brain_dir=tmp_path / "brain", settings_path=settings_path)
    bridge._agentapi = "/usr/bin/fake-agentapi"
    recorded_calls: list[list[str]] = []

    async def fake_run(args: list[str]) -> tuple[int, str, str]:
        recorded_calls.append(args)
        if args[0] == "new-conversation":
            return 0, "11111111-2222-3333-4444-555555555555", ""
        return 0, "ok", ""

    bridge._run_agentapi = fake_run  # type: ignore[method-assign]

    bridge.update_model_settings(
        talk_model="flash_lite",
        talk_effort="",
        coding_model="orchestrator-neon",
        coding_effort="",
    )
    first = await bridge.send_user_utterance("Please fix the tests")
    assert first["status"] == "sent"
    assert recorded_calls[0][0] == "new-conversation"
    assert "--model=flash_lite" in recorded_calls[0]
    assert 'Model="Orchestrator (Neon)"' in recorded_calls[0][-1]

    # Subsequent turn on same conversation keeps --model=flash_lite without repeating coding hint
    second = await bridge.send_user_utterance("How is it going?")
    assert second["status"] == "sent"
    assert recorded_calls[1][:3] == ["send-message", "--as-user", "--model=flash_lite"]
    assert recorded_calls[1][-1] == "How is it going?"

    # Switching coding model announces the updated delegation model once
    bridge.update_model_settings(
        talk_model="gemini-helium",
        talk_effort="low",
        coding_model="gemini-neon",
        coding_effort="xhigh",
    )
    third = await bridge.send_user_utterance("Refactor the parser")
    assert third["status"] == "sent"
    assert "--model=gemini-helium-low" in recorded_calls[2]
    assert 'Model="Gemini Neon (XHigh)"' in recorded_calls[2][-1]


@pytest.mark.asyncio
async def test_lan_and_local_antigravity_model_settings_endpoints(tmp_path: Path) -> None:
    """LAN and local settings endpoints persist Antigravity models alongside GPU state."""
    from server.lan_app import create_lan_app

    class FakeStt:
        def get_acceleration_state(self) -> dict[str, object]:
            return {"gpuEnabled": True, "gpuAvailable": True, "whisperDevice": "cuda"}

        def set_gpu_enabled(self, enabled: bool) -> dict[str, object]:
            return {"gpuEnabled": bool(enabled), "gpuAvailable": True, "whisperDevice": "cuda"}

    cfg = load_config(var_dir_override=tmp_path)
    security = SecurityManager(cfg.devices_path, cfg.hook_token_path)
    bridge = AntigravityBridge(brain_dir=tmp_path / "brain", settings_path=cfg.runtime_settings_path)
    tts = SpeechSynthesizer(
        cfg.piper_model_path,
        settings_path=cfg.voice_settings_path,
        models_dir=cfg.piper_models_dir,
    )
    hub = VoiceSessionHub(stt=FakeStt(), tts=tts, bridge=bridge)  # type: ignore[arg-type]

    code = security.get_pairing_info()["code"]
    token = security.pair_device("127.0.0.1", code, "Test Phone")
    assert token is not None
    headers = {"Authorization": f"Bearer {token}"}

    lan_app = create_lan_app(cfg, security, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=lan_app, client=("127.0.0.1", 50000)),
        base_url="https://127.0.0.1",
    ) as client:
        resp = await client.post(
            "/api/v1/settings",
            json={
                "talkModel": "gemini-4-hydrogen",
                "talkEffort": "low",
                "codingModel": "orchestrator-neon",
                "codingEffort": "",
            },
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["gpuEnabled"] is True
        assert body["antigravity"]["talkModel"] == "gemini-4-hydrogen"
        assert body["antigravity"]["talkEffort"] == "low"
        assert body["antigravity"]["talkModelFlag"] == "gemini-4-hydrogen-low"
        assert body["antigravity"]["codingModel"] == "orchestrator-neon"
        assert body["antigravity"]["codingSubagentModel"] == "Orchestrator (Neon)"
        assert len(body["antigravity"]["talkCatalog"]) >= 5
        assert len(body["antigravity"]["codingCatalog"]) >= 5

    local_app = create_local_app(cfg, security, bridge, hub, "AA:BB:CC")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://127.0.0.1"
    ) as client:
        resp = await client.get("/api/v1/antigravity/settings")
        assert resp.status_code == 200
        assert resp.json()["talkModel"] == "gemini-4-hydrogen"
