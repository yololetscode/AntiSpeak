"""Real end-to-end WSS audio round-trip test using live Piper TTS and faster-whisper."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import ssl
import subprocess
import time

import httpx
import pytest
import websockets

from server.config import (
    DEFAULT_PIPER_MODEL,
    HOOK_TOKEN_HEADER,
    INPUT_FRAME_BYTES,
    INPUT_SAMPLE_RATE,
    load_config,
)
from server.main import run_server


def _free_port() -> int:
    """Pick an unused ephemeral TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _synthesize_16khz_pcm(text: str) -> bytes:
    """Synthesize spoken test audio with Piper and resample to 16 kHz PCM16."""
    from piper_tts import PiperVoice

    voice = PiperVoice.load(str(DEFAULT_PIPER_MODEL))
    chunks = list(voice.synthesize(text))
    raw_pcm = b"".join(c.audio_int16_bytes for c in chunks)
    src_rate = int(getattr(chunks[0], "sample_rate", 22050))
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(src_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-f",
            "s16le",
            "-ar",
            str(INPUT_SAMPLE_RATE),
            "-ac",
            "1",
            "pipe:1",
        ],
        input=raw_pcm,
        capture_output=True,
        check=True,
    )
    return proc.stdout


@pytest.mark.asyncio
async def test_e2e_wss_audio_roundtrip(tmp_path: Path) -> None:
    """Stream real Piper audio over WSS, transcribe with Whisper, reply via hook, receive PCM."""
    lan_port = _free_port()
    control_port = _free_port()
    base_cfg = load_config(var_dir_override=tmp_path)
    cfg = base_cfg.__class__(
        lan_host="127.0.0.1",
        lan_port=lan_port,
        control_host="127.0.0.1",
        control_port=control_port,
        var_dir=tmp_path,
        piper_model_path=base_cfg.piper_model_path,
        whisper_model="small",
        tts_engine="piper",
        enable_mdns=False,
        web_dir=base_cfg.web_dir,
    )

    server_task = asyncio.create_task(run_server(cfg))
    try:
        # Wait for health endpoint to come alive.
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            for _ in range(40):
                try:
                    resp = await client.get(f"https://127.0.0.1:{lan_port}/api/v1/health")
                    if resp.status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.1)
            else:
                pytest.fail("AntiSpeak LAN server did not start in time")

            status_resp = await client.get(f"http://127.0.0.1:{control_port}/api/v1/status")
            assert status_resp.status_code == 200
            pair_code = status_resp.json()["pairing"]["code"]

            pair_resp = await client.post(
                f"https://127.0.0.1:{lan_port}/api/v1/pair",
                json={"code": pair_code, "deviceName": "E2E-Phone"},
            )
            assert pair_resp.status_code == 200
            token = pair_resp.json()["token"]
            hook_token = cfg.hook_token_path.read_text(encoding="utf-8").strip()

            # Pre-attach a synthetic conversation so the test avoids creating a real chat
            # and satisfies strict conversation-ID filtering in ingest_reply.
            attach_resp = await client.post(
                f"http://127.0.0.1:{control_port}/internal/attach",
                headers={HOOK_TOKEN_HEADER: hook_token},
                json={"conversationId": "00000000-0000-0000-0000-000000000001"},
            )
            assert attach_resp.status_code == 200

        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        ws_url = f"wss://127.0.0.1:{lan_port}/api/v1/ws"
        async with websockets.connect(
            ws_url,
            ssl=ssl_ctx,
            additional_headers={"Authorization": f"Bearer {token}"},
        ) as ws:
            # Verify initial state + session_ready frames.
            ready_seen = False
            for _ in range(3):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                if msg.get("type") == "session_ready":
                    ready_seen = True
                    break
            assert ready_seen is True

            # Stream real spoken audio + end_utterance control frame.
            pcm_in = await asyncio.to_thread(_synthesize_16khz_pcm, "Hello AntiSpeak testing one two three.")
            for offset in range(0, len(pcm_in), INPUT_FRAME_BYTES):
                await ws.send(pcm_in[offset : offset + INPUT_FRAME_BYTES])
            await ws.send(json.dumps({"type": "end_utterance"}))

            # Expect a user transcript from live faster-whisper.
            user_transcript = ""
            deadline = time.time() + 25.0
            while time.time() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=25.0)
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    if msg.get("type") == "transcript" and msg.get("role") == "user":
                        user_transcript = msg.get("text", "")
                        break
            assert "hello" in user_transcript.lower() or "testing" in user_transcript.lower()

            # Inject an assistant reply through the authenticated loopback hook API.
            async with httpx.AsyncClient(timeout=5.0) as client:
                reply_resp = await client.post(
                    f"http://127.0.0.1:{control_port}/internal/reply",
                    headers={HOOK_TOKEN_HEADER: hook_token},
                    json={
                        "conversationId": "00000000-0000-0000-0000-000000000001",
                        "stepIndex": 1,
                        "content": "Loud and clear from AntiSpeak.",
                    },
                )
                assert reply_resp.status_code == 200
                assert reply_resp.json()["delivered"] is True

            # Verify Piper PCM bytes stream back over WSS followed by tts_end.
            received_pcm = bytearray()
            tts_ended = False
            deadline = time.time() + 15.0
            while time.time() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                if isinstance(raw, (bytes, bytearray)):
                    received_pcm.extend(raw)
                    continue
                msg = json.loads(raw)
                if msg.get("type") == "tts_end":
                    tts_ended = True
                    break
            assert tts_ended is True
            assert len(received_pcm) > 10000

            # Verify live voice barge-in interrupts an actively speaking long reply over WSS.
            async with httpx.AsyncClient(timeout=5.0) as client:
                long_reply_resp = await client.post(
                    f"http://127.0.0.1:{control_port}/internal/reply",
                    headers={HOOK_TOKEN_HEADER: hook_token},
                    json={
                        "conversationId": "00000000-0000-0000-0000-000000000001",
                        "stepIndex": 2,
                        "content": (
                            "Here is a longer spoken update covering release notes, configuration "
                            "details, and verification status across all active components so that "
                            "the user has plenty of time to interrupt mid-sentence."
                        ),
                    },
                )
                assert long_reply_resp.status_code == 200
                assert long_reply_resp.json()["delivered"] is True

            # Wait until AI enters ai_speaking and starts streaming PCM bytes.
            saw_ai_chunk = False
            deadline = time.time() + 10.0
            while time.time() < deadline:
                raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
                    saw_ai_chunk = True
                    break
            assert saw_ai_chunk is True

            # Stream a realistic phone-level spoken interruption ("Hold on, wait a second.").
            interrupt_pcm = await asyncio.to_thread(
                _synthesize_16khz_pcm, "Hold on, wait a second."
            )
            import numpy as np

            scaled_interrupt = (
                np.clip(
                    np.frombuffer(interrupt_pcm, dtype=np.int16).astype(np.float32) * 0.35,
                    -32768,
                    32767,
                )
                .astype(np.int16)
                .tobytes()
            )
            for offset in range(0, len(scaled_interrupt), INPUT_FRAME_BYTES):
                await ws.send(scaled_interrupt[offset : offset + INPUT_FRAME_BYTES])

            saw_cancel = False
            saw_user_speaking = False
            deadline = time.time() + 10.0
            while time.time() < deadline and not (saw_cancel and saw_user_speaking):
                raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                if isinstance(raw, str):
                    msg = json.loads(raw)
                    if msg.get("type") == "tts_cancel":
                        saw_cancel = True
                    elif msg.get("type") == "state" and msg.get("state") == "user_speaking":
                        saw_user_speaking = True
            assert saw_cancel is True
            assert saw_user_speaking is True
    finally:
        server_task.cancel()
        try:
            await server_task
        except asyncio.CancelledError:
            pass
