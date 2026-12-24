#!/usr/bin/env python3
"""Minimal stdio JSON-RPC MCP server exposing AntiSpeak control tools."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, Final
import urllib.request

CONTROL_BASE_URL: Final[str] = "http://127.0.0.1:8766"
HOOK_TOKEN_PATH: Final[Path] = Path("/home/james/Documents/AppProjects/AntiSpeak/var/hook.token")
PROTOCOL_VERSION: Final[str] = "2024-11-05"

TOOLS: Final[list[dict[str, Any]]] = [
    {
        "name": "antispeak_status",
        "description": "Get AntiSpeak LAN bridge status, connected phone state, and active conversation ID.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "antispeak_attach",
        "description": "Attach the AntiSpeak mobile voice session to a specific Antigravity conversation ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Target conversation UUID"}
            },
            "required": ["conversation_id"],
        },
    },
    {
        "name": "antispeak_speak",
        "description": "Synthesize and speak a short message aloud on the connected Android phone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Plain text to speak aloud"},
                "keep_thinking": {
                    "type": "boolean",
                    "description": "Resume background thinking sound after speaking an in-progress estimate.",
                },
                "checkin_after_seconds": {
                    "type": "number",
                    "description": "Optional delay in seconds before the next check-in when keep_thinking is true.",
                },
            },
            "required": ["text"],
        },
    },
]


def _http_get_json(path: str) -> dict[str, Any]:
    """Perform a loopback GET request and decode JSON."""
    with urllib.request.urlopen(f"{CONTROL_BASE_URL}{path}", timeout=2.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_internal(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Perform an authenticated loopback POST request to AntiSpeak."""
    if not HOOK_TOKEN_PATH.exists():
        return {"error": "hook_token_missing"}
    token = HOOK_TOKEN_PATH.read_text(encoding="utf-8").strip()
    req = urllib.request.Request(
        f"{CONTROL_BASE_URL}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-AntiSpeak-Hook-Token": token,
        },
    )
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch an MCP tool call to the AntiSpeak loopback API."""
    if name == "antispeak_status":
        status = _http_get_json("/api/v1/status")
        return {
            "lanIp": status.get("lanIp"),
            "lanPort": status.get("lanPort"),
            "session": status.get("session"),
        }
    if name == "antispeak_attach":
        conv_id = str(args.get("conversation_id") or "").strip()
        return _http_post_internal("/internal/attach", {"conversationId": conv_id})
    if name == "antispeak_speak":
        text = str(args.get("text") or "").strip()
        keep_thinking = bool(args.get("keep_thinking", False))
        payload: dict[str, Any] = {"text": text, "keepThinking": keep_thinking}
        checkin_after = args.get("checkin_after_seconds")
        if checkin_after is not None:
            payload["checkinAfterSeconds"] = float(checkin_after)
        return _http_post_internal("/internal/speak", payload)
    raise ValueError(f"Unknown tool: {name}")


def _handle_request(request: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    method = str(request.get("method") or "")
    req_id = request.get("id")
    if req_id is None:
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "antispeak", "version": "1.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        try:
            result = _call_tool(str(params.get("name") or ""), params.get("arguments") or {})
            payload = {"content": [{"type": "text", "text": json.dumps(result)}]}
            return {"jsonrpc": "2.0", "id": req_id, "result": payload}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    """Serve newline-delimited JSON-RPC messages over stdio."""
    for raw_line in sys.stdin:
        if not raw_line.strip():
            continue
        try:
            request = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        response = _handle_request(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
