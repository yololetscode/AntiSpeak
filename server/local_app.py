"""Loopback-only control plane, pairing dashboard, and internal hook/MCP API."""

from __future__ import annotations

import base64
import io
from typing import Final
import urllib.parse

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
import qrcode
import qrcode.image.svg

from server.antigravity_bridge import AntigravityBridge
from server.apk_updater import get_apk_metadata
from server.config import APP_NAME, HOOK_TOKEN_HEADER, ServerConfig, detect_lan_ip
from server.context_compactor import (
    MAX_COMPACT_IDLE_MINUTES,
    MAX_COMPACT_TARGET_RATIO,
    MAX_COMPACT_TURN_THRESHOLD,
    MAX_RECENT_TURNS_KEEP,
    MIN_COMPACT_IDLE_MINUTES,
    MIN_COMPACT_TARGET_RATIO,
    MIN_COMPACT_TURN_THRESHOLD,
    MIN_RECENT_TURNS_KEEP,
)
from server.security import SecurityManager
from server.voice_catalog import (
    DEFAULT_STYLE_ID,
    MAX_EXPRESSIVENESS,
    MAX_SPEED,
    MIN_EXPRESSIVENESS,
    MIN_SPEED,
)
from server.voice_session import VoiceSessionHub

CSP_HEADER: Final[str] = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


class SpeakRequest(BaseModel):
    """Text to synthesize and speak immediately on the connected phone."""

    text: str = Field(min_length=1, max_length=2000)
    keepThinking: bool = False
    checkinAfterSeconds: float | None = Field(default=None, ge=1.0, le=300.0)


class VoiceSettingsRequest(BaseModel):
    """Requested active voice model and speaking-style parameters."""

    voiceId: str = Field(min_length=1, max_length=128)
    styleId: str = Field(default=DEFAULT_STYLE_ID, min_length=1, max_length=32)
    speed: float | None = Field(default=None, ge=MIN_SPEED, le=MAX_SPEED)
    expressiveness: float | None = Field(
        default=None, ge=MIN_EXPRESSIVENESS, le=MAX_EXPRESSIVENESS
    )


class VoicePreviewRequest(BaseModel):
    """Optional parameters for synthesizing a non-persistent browser WAV preview."""

    text: str | None = Field(default=None, min_length=1, max_length=300)
    voiceId: str | None = Field(default=None, min_length=1, max_length=128)
    styleId: str | None = Field(default=None, min_length=1, max_length=32)
    speed: float | None = Field(default=None, ge=MIN_SPEED, le=MAX_SPEED)
    expressiveness: float | None = Field(
        default=None, ge=MIN_EXPRESSIVENESS, le=MAX_EXPRESSIVENESS
    )


class RuntimeSettingsRequest(BaseModel):
    """Runtime performance and voice auto-compaction settings update for loopback API."""

    gpuAcceleration: bool | None = None
    talkModel: str | None = Field(default=None, max_length=64)
    talkEffort: str | None = Field(default=None, max_length=16)
    codingModel: str | None = Field(default=None, max_length=64)
    codingEffort: str | None = Field(default=None, max_length=16)
    autoCompactEnabled: bool | None = None
    autoCompactTurnThreshold: int | None = Field(
        default=None, ge=MIN_COMPACT_TURN_THRESHOLD, le=MAX_COMPACT_TURN_THRESHOLD
    )
    autoCompactIdleMinutes: float | None = Field(
        default=None, ge=MIN_COMPACT_IDLE_MINUTES, le=MAX_COMPACT_IDLE_MINUTES
    )
    autoCompactTargetRatio: float | None = Field(
        default=None, ge=MIN_COMPACT_TARGET_RATIO, le=MAX_COMPACT_TARGET_RATIO
    )
    autoCompactRecentTurns: int | None = Field(
        default=None, ge=MIN_RECENT_TURNS_KEEP, le=MAX_RECENT_TURNS_KEEP
    )


class AntigravitySettingsRequest(BaseModel):
    """Antigravity talk and coding model selection update for the loopback API."""

    talkModel: str | None = Field(default=None, max_length=64)
    talkEffort: str | None = Field(default=None, max_length=16)
    codingModel: str | None = Field(default=None, max_length=64)
    codingEffort: str | None = Field(default=None, max_length=16)


class AttachRequest(BaseModel):
    """Conversation ID to link with the active voice session."""

    conversationId: str = Field(min_length=8, max_length=128)


class HookReplyRequest(BaseModel):
    """Assistant reply payload forwarded by the Antigravity Stop/PostInvocation hook."""

    conversationId: str = Field(min_length=1, max_length=128)
    stepIndex: int = Field(ge=0)
    content: str = Field(min_length=1, max_length=8000)


def _build_pairing_uri(host: str, port: int, code: str, fingerprint: str) -> str:
    """Build the antispeak:// pairing deep-link encoded into the QR code."""
    params = urllib.parse.urlencode(
        {"host": host, "port": str(port), "code": code, "fp": fingerprint}
    )
    return f"antispeak://pair?{params}"


async def _build_local_settings_response(session_hub: VoiceSessionHub) -> dict[str, object]:
    """Combine GPU telemetry, Antigravity models, compaction, and usage readout."""
    payload: dict[str, object] = dict(session_hub.get_acceleration_state())
    payload["antigravity"] = session_hub.get_antigravity_settings()
    payload["compaction"] = session_hub.get_compaction_state()
    payload["usage"] = await session_hub.refresh_usage_state()
    return payload


def _has_local_model_update(payload: RuntimeSettingsRequest) -> bool:
    """Return True when the local settings request updates an Antigravity model field."""
    return any(
        val is not None
        for val in (
            payload.talkModel,
            payload.talkEffort,
            payload.codingModel,
            payload.codingEffort,
        )
    )


def _has_local_compaction_update(payload: RuntimeSettingsRequest) -> bool:
    """Return True when the local settings request updates a compaction field."""
    return any(
        val is not None
        for val in (
            payload.autoCompactEnabled,
            payload.autoCompactTurnThreshold,
            payload.autoCompactIdleMinutes,
            payload.autoCompactTargetRatio,
            payload.autoCompactRecentTurns,
        )
    )


def _render_qr_data_uri(payload: str) -> str:
    """Render a self-contained SVG QR code as a base64 data URI."""
    image = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buffer = io.BytesIO()
    image.save(buffer)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def create_local_app(
    config: ServerConfig,
    security: SecurityManager,
    bridge: AntigravityBridge,
    session_hub: VoiceSessionHub,
    tls_fingerprint: str,
) -> FastAPI:
    """Build the loopback-only dashboard and authenticated hook/MCP API."""
    app = FastAPI(title=f"{APP_NAME} Control", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def _status_payload() -> dict[str, object]:
        lan_ip = detect_lan_ip()
        pairing = security.get_pairing_info()
        pair_uri = _build_pairing_uri(lan_ip, config.lan_port, pairing["code"], tls_fingerprint)
        return {
            "service": APP_NAME,
            "lanIp": lan_ip,
            "lanPort": config.lan_port,
            "tlsFingerprint": tls_fingerprint,
            "pairing": pairing,
            "pairUri": pair_uri,
            "qrDataUri": _render_qr_data_uri(pair_uri),
            "firewallCommand": f"sudo ufw allow from 192.168.0.0/16 to any port {config.lan_port} proto tcp",
            "session": session_hub.get_status(),
            "voice": session_hub.get_voice_state(),
            "acceleration": session_hub.get_acceleration_state(),
            "antigravity": session_hub.get_antigravity_settings(),
            "compaction": session_hub.get_compaction_state(),
            "usage": session_hub.get_usage_state(),
            "apk": get_apk_metadata(config.apk_path, config.apk_manifest_path),
        }

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(config.web_dir / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/styles.css")
    async def styles() -> FileResponse:
        return FileResponse(config.web_dir / "styles.css", media_type="text/css")

    @app.get("/app.js")
    async def script() -> FileResponse:
        return FileResponse(config.web_dir / "app.js", media_type="application/javascript")

    @app.get("/api/v1/status")
    async def status() -> dict[str, object]:
        return _status_payload()

    @app.post("/api/v1/pairing-code/rotate")
    async def rotate_code() -> dict[str, object]:
        security.rotate_pairing_code()
        return _status_payload()

    @app.post("/api/v1/test-speak")
    async def test_speak(payload: SpeakRequest | None = None) -> dict[str, object]:
        text = payload.text if payload else "AntiSpeak audio test. Your glowing ribbon is connected."
        await session_hub.speak_text(text)
        return {"ok": True, "connected": session_hub.is_connected}

    @app.get("/api/v1/settings")
    async def get_settings() -> dict[str, object]:
        return await _build_local_settings_response(session_hub)

    @app.post("/api/v1/settings")
    async def update_settings(payload: RuntimeSettingsRequest) -> dict[str, object]:
        if payload.gpuAcceleration is not None:
            await session_hub.set_gpu_enabled(payload.gpuAcceleration)
        if _has_local_model_update(payload):
            await session_hub.update_antigravity_settings(
                talk_model=payload.talkModel,
                talk_effort=payload.talkEffort,
                coding_model=payload.codingModel,
                coding_effort=payload.codingEffort,
            )
        if _has_local_compaction_update(payload):
            await session_hub.update_compaction_settings(
                enabled=payload.autoCompactEnabled,
                turn_threshold=payload.autoCompactTurnThreshold,
                idle_minutes=payload.autoCompactIdleMinutes,
                target_ratio=payload.autoCompactTargetRatio,
                recent_turns_to_keep=payload.autoCompactRecentTurns,
            )
        return await _build_local_settings_response(session_hub)

    @app.get("/api/v1/compaction")
    async def get_compaction() -> dict[str, object]:
        return session_hub.get_compaction_state()

    @app.post("/api/v1/compaction/run")
    async def run_compaction() -> dict[str, object]:
        snapshot = session_hub.trigger_compaction(reason="manual")
        return {
            "compacted": snapshot.compacted,
            "reason": snapshot.reason,
            "compressionRatio": snapshot.compression_ratio,
            "charsBefore": snapshot.chars_before,
            "charsAfter": snapshot.chars_after,
            "turnsSummarized": snapshot.turns_summarized,
            "recentTurnsKept": snapshot.recent_turns_kept,
            "compaction": session_hub.get_compaction_state(),
            "usage": await session_hub.refresh_usage_state(),
        }

    @app.get("/api/v1/usage")
    async def get_usage(refresh: bool = False) -> dict[str, object]:
        return await session_hub.refresh_usage_state(force=refresh)

    @app.get("/api/v1/antigravity/settings")
    async def get_antigravity_settings() -> dict[str, object]:
        return session_hub.get_antigravity_settings()

    @app.post("/api/v1/antigravity/settings")
    async def update_antigravity_settings(payload: AntigravitySettingsRequest) -> dict[str, object]:
        return await session_hub.update_antigravity_settings(
            talk_model=payload.talkModel,
            talk_effort=payload.talkEffort,
            coding_model=payload.codingModel,
            coding_effort=payload.codingEffort,
        )

    @app.post("/api/v1/apk/push")
    async def push_apk() -> dict[str, object]:
        meta = get_apk_metadata(config.apk_path, config.apk_manifest_path)
        pushed = await session_hub.push_apk_update(meta)
        return {"pushed": pushed, "connected": session_hub.is_connected, "apk": meta}

    @app.get("/api/v1/voice")
    async def get_voice() -> dict[str, object]:
        return session_hub.get_voice_state()

    @app.post("/api/v1/voice")
    async def update_voice(payload: VoiceSettingsRequest) -> JSONResponse:
        try:
            updated = await session_hub.update_voice_settings(
                voice_id=payload.voiceId,
                style_id=payload.styleId,
                speed=payload.speed,
                expressiveness=payload.expressiveness,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return JSONResponse(status_code=200, content=updated)

    @app.post("/api/v1/voice/preview")
    async def preview_voice(payload: VoicePreviewRequest | None = None) -> Response:
        req = payload or VoicePreviewRequest()
        try:
            wav_bytes = await session_hub.synthesize_preview_wav(
                text=req.text,
                voice_id=req.voiceId,
                style_id=req.styleId,
                speed=req.speed,
                expressiveness=req.expressiveness,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return Response(
            content=wav_bytes,
            media_type="audio/wav",
            headers={"Cache-Control": "no-store"},
        )

    def _require_hook_token(header_token: str | None) -> JSONResponse | None:
        if security.verify_hook_token(header_token):
            return None
        return JSONResponse(status_code=401, content={"error": "invalid_hook_token"})

    @app.post("/internal/reply")
    async def internal_reply(
        payload: HookReplyRequest,
        x_antispeak_hook_token: str | None = Header(default=None, alias=HOOK_TOKEN_HEADER),
    ) -> JSONResponse:
        denied = _require_hook_token(x_antispeak_hook_token)
        if denied is not None:
            return denied
        delivered = await bridge.ingest_reply(
            payload.conversationId, payload.stepIndex, payload.content
        )
        return JSONResponse(status_code=200, content={"delivered": delivered})

    @app.post("/internal/attach")
    async def internal_attach(
        payload: AttachRequest,
        x_antispeak_hook_token: str | None = Header(default=None, alias=HOOK_TOKEN_HEADER),
    ) -> JSONResponse:
        denied = _require_hook_token(x_antispeak_hook_token)
        if denied is not None:
            return denied
        session_hub.attach_conversation(payload.conversationId)
        return JSONResponse(status_code=200, content={"attached": payload.conversationId})

    @app.post("/internal/speak")
    async def internal_speak(
        payload: SpeakRequest,
        x_antispeak_hook_token: str | None = Header(default=None, alias=HOOK_TOKEN_HEADER),
    ) -> JSONResponse:
        denied = _require_hook_token(x_antispeak_hook_token)
        if denied is not None:
            return denied
        await session_hub.speak_text(
            payload.text,
            resume_thinking=payload.keepThinking,
            next_checkin_s=payload.checkinAfterSeconds,
        )
        return JSONResponse(status_code=200, content={"spoken": True, "connected": session_hub.is_connected})

    @app.post("/internal/apk/push")
    async def internal_push_apk(
        x_antispeak_hook_token: str | None = Header(default=None, alias=HOOK_TOKEN_HEADER),
    ) -> JSONResponse:
        denied = _require_hook_token(x_antispeak_hook_token)
        if denied is not None:
            return denied
        meta = get_apk_metadata(config.apk_path, config.apk_manifest_path)
        pushed = await session_hub.push_apk_update(meta)
        return JSONResponse(
            status_code=200,
            content={"pushed": pushed, "connected": session_hub.is_connected, "apk": meta},
        )

    return app
