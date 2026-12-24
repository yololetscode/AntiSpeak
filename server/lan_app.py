"""LAN HTTPS/WSS FastAPI application for paired Android clients."""

from __future__ import annotations

import json
import logging
from typing import Final

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from server.apk_updater import get_apk_metadata
from server.config import APP_NAME, APP_VERSION, ServerConfig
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
from server.security import SecurityManager, is_allowed_lan_ip
from server.voice_session import VoiceSessionHub

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.lan")


class PairRequest(BaseModel):
    """Payload submitted by the Android app to exchange a pairing code for a token."""

    code: str = Field(min_length=4, max_length=12)
    deviceName: str = Field(default="Android Phone", max_length=64)


class LanSettingsRequest(BaseModel):
    """Authenticated runtime settings update from the paired Android client."""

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


async def _build_lan_settings_response(session_hub: VoiceSessionHub) -> dict[str, object]:
    """Combine GPU telemetry, Antigravity models, voice compaction, and usage readout."""
    payload: dict[str, object] = dict(session_hub.get_acceleration_state())
    payload["antigravity"] = session_hub.get_antigravity_settings()
    payload["compaction"] = session_hub.get_compaction_state()
    payload["usage"] = await session_hub.refresh_usage_state()
    return payload


def _has_compaction_update(payload: LanSettingsRequest) -> bool:
    """Return True when the settings update touches any voice auto-compaction field."""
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


def _extract_bearer(header_value: str | None) -> str | None:
    """Parse an Authorization: Bearer <token> header value."""
    if not header_value:
        return None
    parts = header_value.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def create_lan_app(
    config: ServerConfig,
    security: SecurityManager,
    session_hub: VoiceSessionHub,
    tls_fingerprint: str,
) -> FastAPI:
    """Build the FastAPI app serving health, pairing, and full-duplex voice WSS."""
    app = FastAPI(title=f"{APP_NAME} LAN", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def enforce_lan_only(request: Request, call_next):
        client_host = request.client.host if request.client else None
        if not is_allowed_lan_ip(client_host):
            return JSONResponse(status_code=403, content={"error": "lan_only"})
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/api/v1/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "service": APP_NAME,
            "version": APP_VERSION,
            "tlsFingerprint": tls_fingerprint,
            "bridgeMode": session_hub.get_status()["bridgeMode"],
            "port": config.lan_port,
        }

    @app.post("/api/v1/pair")
    async def pair(payload: PairRequest, request: Request) -> JSONResponse:
        client_ip = request.client.host if request.client else "unknown"
        try:
            token = security.pair_device(client_ip, payload.code, payload.deviceName)
        except PermissionError:
            return JSONResponse(status_code=429, content={"error": "rate_limited"})
        if token is None:
            return JSONResponse(status_code=401, content={"error": "invalid_or_expired_code"})
        LOGGER.info("Paired device '%s' from %s", payload.deviceName[:32], client_ip)
        return JSONResponse(
            status_code=200,
            content={
                "token": token,
                "tlsFingerprint": tls_fingerprint,
                "service": APP_NAME,
                "version": APP_VERSION,
            },
        )

    @app.get("/api/v1/settings")
    async def get_lan_settings(request: Request) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        return JSONResponse(
            status_code=200,
            content=await _build_lan_settings_response(session_hub),
        )

    @app.post("/api/v1/settings")
    async def update_lan_settings(payload: LanSettingsRequest, request: Request) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        if payload.gpuAcceleration is not None:
            await session_hub.set_gpu_enabled(payload.gpuAcceleration)
        has_model_update = any(
            val is not None
            for val in (
                payload.talkModel,
                payload.talkEffort,
                payload.codingModel,
                payload.codingEffort,
            )
        )
        if has_model_update:
            await session_hub.update_antigravity_settings(
                talk_model=payload.talkModel,
                talk_effort=payload.talkEffort,
                coding_model=payload.codingModel,
                coding_effort=payload.codingEffort,
            )
        if _has_compaction_update(payload):
            await session_hub.update_compaction_settings(
                enabled=payload.autoCompactEnabled,
                turn_threshold=payload.autoCompactTurnThreshold,
                idle_minutes=payload.autoCompactIdleMinutes,
                target_ratio=payload.autoCompactTargetRatio,
                recent_turns_to_keep=payload.autoCompactRecentTurns,
            )
        return JSONResponse(
            status_code=200,
            content=await _build_lan_settings_response(session_hub),
        )

    @app.get("/api/v1/compaction")
    async def get_lan_compaction(request: Request) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        return JSONResponse(status_code=200, content=session_hub.get_compaction_state())

    @app.post("/api/v1/compaction/run")
    async def run_lan_compaction(request: Request) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        snapshot = session_hub.trigger_compaction(reason="manual")
        return JSONResponse(
            status_code=200,
            content={
                "compacted": snapshot.compacted,
                "reason": snapshot.reason,
                "compressionRatio": snapshot.compression_ratio,
                "charsBefore": snapshot.chars_before,
                "charsAfter": snapshot.chars_after,
                "turnsSummarized": snapshot.turns_summarized,
                "recentTurnsKept": snapshot.recent_turns_kept,
                "compaction": session_hub.get_compaction_state(),
                "usage": await session_hub.refresh_usage_state(),
            },
        )

    @app.get("/api/v1/usage")
    async def get_lan_usage(request: Request, refresh: bool = False) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        return JSONResponse(
            status_code=200,
            content=await session_hub.refresh_usage_state(force=refresh),
        )

    @app.get("/api/v1/apk/info")
    async def get_lan_apk_info(request: Request) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        meta = get_apk_metadata(config.apk_path, config.apk_manifest_path)
        return JSONResponse(status_code=200, content=meta)

    @app.get("/api/v1/apk/download")
    async def download_lan_apk(request: Request):
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        meta = get_apk_metadata(config.apk_path, config.apk_manifest_path)
        if not meta.get("available"):
            return JSONResponse(status_code=404, content={"error": "apk_not_available"})
        return FileResponse(
            config.apk_path,
            media_type="application/vnd.android.package-archive",
            filename="AntiSpeak.apk",
            headers={"X-Apk-Sha256": str(meta["sha256"])},
        )

    @app.websocket("/api/v1/ws")
    async def voice_ws(ws: WebSocket) -> None:
        client_ip = ws.client.host if ws.client else None
        if not is_allowed_lan_ip(client_ip):
            await ws.close(code=1008, reason="lan_only")
            return
        token = _extract_bearer(ws.headers.get("authorization"))
        device = security.verify_bearer_token(token)
        if device is None:
            await ws.close(code=1008, reason="unauthorized")
            return
        await ws.accept()
        device_name = str(device.get("name") or "Android Phone")
        LOGGER.info("Voice session connected from '%s' (%s)", device_name, client_ip)
        await session_hub.attach_websocket(ws, device_name)
        await _pump_websocket(ws, session_hub)

    return app


async def _pump_websocket(ws: WebSocket, session_hub: VoiceSessionHub) -> None:
    """Read incoming binary audio and JSON control frames until disconnect."""
    try:
        while True:
            packet = await ws.receive()
            if packet.get("type") == "websocket.disconnect":
                break
            raw_bytes = packet.get("bytes")
            if raw_bytes is not None:
                await session_hub.handle_audio_frame(raw_bytes)
                continue
            raw_text = packet.get("text")
            if raw_text:
                await _dispatch_text_frame(raw_text, session_hub)
    except WebSocketDisconnect:
        pass
    finally:
        await session_hub.detach_websocket(ws)
        LOGGER.info("Voice session disconnected")


async def _dispatch_text_frame(raw_text: str, session_hub: VoiceSessionHub) -> None:
    """Parse and route one JSON control message safely."""
    try:
        message = json.loads(raw_text)
    except json.JSONDecodeError:
        return
    if isinstance(message, dict):
        await session_hub.handle_control(message)
