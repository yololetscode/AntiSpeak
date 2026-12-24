"""AntiSpeak server entrypoint launching LAN WSS and loopback control servers."""

from __future__ import annotations

import asyncio
import logging
from typing import Final

import uvicorn

from server.antigravity_bridge import AntigravityBridge
from server.apk_updater import get_apk_metadata
from server.config import ServerConfig, detect_lan_ip, load_config
from server.discovery import LanBroadcaster
from server.lan_app import create_lan_app
from server.local_app import create_local_app
from server.security import SecurityManager, ensure_tls_certificate
from server.stt import WhisperTranscriber
from server.tts import SpeechSynthesizer
from server.voice_session import VoiceSessionHub

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.main")


async def run_server(config: ServerConfig) -> None:
    """Start both FastAPI servers, mDNS advertisement, and transcript watcher."""
    tls_fingerprint = ensure_tls_certificate(config.cert_path, config.key_path)
    security = SecurityManager(config.devices_path, config.hook_token_path)
    stt = WhisperTranscriber(
        model_name=config.whisper_model,
        settings_path=config.runtime_settings_path,
    )
    tts = SpeechSynthesizer(
        config.piper_model_path,
        engine=config.tts_engine,
        settings_path=config.voice_settings_path,
        models_dir=config.piper_models_dir,
        kokoro_models_dir=config.kokoro_models_dir,
    )
    bridge = AntigravityBridge(settings_path=config.runtime_settings_path)
    session_hub = VoiceSessionHub(
        stt=stt,
        tts=tts,
        bridge=bridge,
        apk_metadata_provider=lambda: get_apk_metadata(
            config.apk_path, config.apk_manifest_path
        ),
        settings_path=config.runtime_settings_path,
    )

    async def _on_reply(_conv_id: str, text: str) -> None:
        await session_hub.speak_text(text)

    bridge.set_reply_callback(_on_reply)
    bridge.start_watcher()
    session_hub.start_compaction_monitor()

    lan_app = create_lan_app(config, security, session_hub, tls_fingerprint)
    local_app = create_local_app(config, security, bridge, session_hub, tls_fingerprint)

    broadcaster = LanBroadcaster(config.lan_port, tls_fingerprint, enabled=config.enable_mdns)
    broadcaster.start()

    async def _warm_models() -> None:
        """Pre-load Whisper STT and active Piper TTS in background threads."""
        try:
            await asyncio.gather(
                asyncio.to_thread(stt.ensure_loaded),
                asyncio.to_thread(tts.warm_active_voice),
            )
            LOGGER.info("Pre-warmed STT (%s) and TTS (%s)", stt.device, tts.engine)
        except Exception as exc:
            LOGGER.warning("Background model warm-up failed: %s", exc)

    warm_task = asyncio.create_task(_warm_models())

    lan_ip = detect_lan_ip()
    LOGGER.info("LAN WSS listening on https://%s:%d", lan_ip, config.lan_port)
    LOGGER.info("Control dashboard on http://%s:%d", config.control_host, config.control_port)
    LOGGER.info("TLS SHA-256 fingerprint: %s", tls_fingerprint)
    LOGGER.info("Bridge mode: %s | TTS: %s", bridge.mode, tts.engine)

    lan_server = uvicorn.Server(
        uvicorn.Config(
            lan_app,
            host=config.lan_host,
            port=config.lan_port,
            ssl_certfile=str(config.cert_path),
            ssl_keyfile=str(config.key_path),
            log_level="warning",
            ws_ping_interval=20,
            ws_ping_timeout=20,
        )
    )
    local_server = uvicorn.Server(
        uvicorn.Config(
            local_app,
            host=config.control_host,
            port=config.control_port,
            log_level="warning",
        )
    )

    try:
        await asyncio.gather(lan_server.serve(), local_server.serve())
    finally:
        warm_task.cancel()
        await asyncio.gather(warm_task, return_exceptions=True)
        broadcaster.stop()
        await session_hub.stop_compaction_monitor()
        await bridge.stop_watcher()


def main() -> int:
    """Configure structured logging and run the async server."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config()
    try:
        asyncio.run(run_server(config))
    except KeyboardInterrupt:
        LOGGER.info("AntiSpeak stopped by user")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
