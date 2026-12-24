"""LAN HTTPS/WSS FastAPI application for paired Android clients."""

from __future__ import annotations

import json
import logging
from typing import Final

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from server.config import APP_NAME, APP_VERSION, ServerConfig
from server.security import SecurityManager, is_allowed_lan_ip
from server.voice_session import VoiceSessionHub

LOGGER: Final[logging.Logger] = logging.getLogger("antispeak.lan")


class PairRequest(BaseModel):
    """Payload submitted by the Android app to exchange a pairing code for a token."""

    code: str = Field(min_length=4, max_length=12)
    deviceName: str = Field(default="Android Phone", max_length=64)


class LanSettingsRequest(BaseModel):
    """Authenticated runtime settings update from the paired Android client."""

    gpuAcceleration: bool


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
        return JSONResponse(status_code=200, content=session_hub.get_acceleration_state())

    @app.post("/api/v1/settings")
    async def update_lan_settings(payload: LanSettingsRequest, request: Request) -> JSONResponse:
        token = _extract_bearer(request.headers.get("authorization"))
        if security.verify_bearer_token(token) is None:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        updated = await session_hub.set_gpu_enabled(payload.gpuAcceleration)
        return JSONResponse(status_code=200, content=updated)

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
