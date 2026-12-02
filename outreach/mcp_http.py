"""Stateless MCP over HTTP (JSON responses), for the hosted app.

Serverless functions can't hold long-lived MCP sessions, so this implements the
small part of the Streamable HTTP transport a tools-only server needs:
initialize, ping, tools/list, tools/call, and notifications. Tool schemas and
execution come from the same MCPServer instance the stdio server uses.
"""
from __future__ import annotations

import logging
from typing import Any

from .mcp_tools import mcp

log = logging.getLogger("outreach.mcp")

try:
    from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS as _SUPPORTED
    _SUPPORTED = list(_SUPPORTED)
except Exception:  # noqa: BLE001
    _SUPPORTED = ["2025-06-18", "2025-03-26", "2024-11-05"]
try:
    from mcp.types import LATEST_PROTOCOL_VERSION as _LATEST
except Exception:  # noqa: BLE001
    _LATEST = _SUPPORTED[0]


def _dump(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(by_alias=True, mode="json", exclude_none=True)
    return obj


def _tool_result(result: Any) -> dict:
    if isinstance(result, tuple):  # SDK 1.x: (content, structured)
        content, structured = result
        out = {"content": [_dump(c) for c in content], "isError": False}
        if structured is not None:
            out["structuredContent"] = structured
        return out
    if isinstance(result, list):
        return {"content": [_dump(c) for c in result], "isError": False}
    out = _dump(result)
    if isinstance(out, dict):
        out.pop("resultType", None)
    return out


async def _handle_one(msg: dict) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid request"}}
    method, mid, params = msg["method"], msg.get("id"), msg.get("params") or {}
    if mid is None:  # notification (e.g. notifications/initialized): no response
        return None
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {
                "protocolVersion": asked if asked in _SUPPORTED else _LATEST,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "outreach-desk", "version": "2.0.0"},
                "instructions": mcp.instructions or "",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [_dump(t) for t in await mcp.list_tools()]}
        elif method == "tools/call":
            try:
                result = _tool_result(await mcp.call_tool(params.get("name", ""), params.get("arguments") or {}))
            except Exception as ex:  # noqa: BLE001  tool errors go back to the model, not as protocol errors
                result = {"content": [{"type": "text", "text": str(ex)}], "isError": True}
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    except Exception as ex:  # noqa: BLE001
        log.exception("MCP %s failed", method)
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(ex)}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


async def handle(payload: Any) -> Any:
    """Returns a response object, a list (batch), or None (notifications only)."""
    if isinstance(payload, list):
        out = [r for r in [await _handle_one(m) for m in payload] if r is not None]
        return out or None
    return await _handle_one(payload)
