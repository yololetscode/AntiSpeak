"""Unit tests for AntiSpeak security, VAD, speech sanitizer, and plugin contracts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import httpx
import numpy as np
import pytest

from server.antigravity_bridge import AntigravityBridge, _extract_error_detail
from server.config import DEFAULT_PIPER_MODEL, DEFAULT_PIPER_MODELS_DIR, INPUT_FRAME_SAMPLES, load_config
from server.local_app import create_local_app
from server.security import (
    SecurityManager,
    ensure_tls_certificate,
    is_allowed_lan_ip,
)
from server.speech_text import sanitize_for_speech
from server.stt import WhisperTranscriber
from server.tts import SpeechSynthesizer
from server.vad import VoiceActivityDetector
from server.voice_catalog import (
    discover_installed_voices,
    load_voice_settings,
    resolve_voice_settings,
    save_voice_settings,
)
from server.voice_session import VoiceSessionHub

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _pcm_frame(amplitude: float, samples: int = INPUT_FRAME_SAMPLES) -> bytes:
    """Create a constant-amplitude PCM16 mono frame."""
    value = int(max(-1.0, min(1.0, amplitude)) * 32767)
    arr = np.full(samples, value, dtype=np.int16)
    return arr.tobytes()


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
    """VAD detects speech start, barge-in when AI is speaking, and trailing silence."""
    vad = VoiceActivityDetector(min_speech_ms=60, end_silence_ms=80)
    loud = _pcm_frame(0.25)
    quiet = _pcm_frame(0.0)

    ev_start = vad.process_frame(loud, ai_speaking=True)
    assert ev_start.kind == "speech_start"
    assert ev_start.barge_in is True

    for _ in range(4):
        vad.process_frame(loud, ai_speaking=False)

    final_ev = None
    for _ in range(6):
        ev = vad.process_frame(quiet, ai_speaking=False)
        if ev.kind == "utterance":
            final_ev = ev
            break
    assert final_ev is not None
    assert len(final_ev.audio_bytes) > 0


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
