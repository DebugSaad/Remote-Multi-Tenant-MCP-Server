"""Shared helpers for the Phase 9 demo and Locust load-test scripts."""

from __future__ import annotations

import base64
import json
from typing import Any


def load_username(prefix: str, index: int) -> str:
    """Return the deterministic Keycloak username for a zero-based user index."""
    return f"{prefix}{index + 1:03d}"


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying it, for test script bookkeeping."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Token is not a three-part JWT")
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
    data = json.loads(decoded.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JWT payload is not an object")
    return data


def parse_mcp_response(text: str) -> dict[str, Any]:
    """Parse a JSON-RPC response from either SSE or plain JSON."""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("data:"):
            return json.loads(stripped[len("data:"):].strip())
    return json.loads(text)


def extract_tool_value(payload: dict[str, Any]) -> Any:
    """Extract the tool's structured or text value from an MCP result payload."""
    if "jsonrpc" in payload and "result" in payload:
        payload = payload["result"]
    if not isinstance(payload, dict):
        return payload

    if "structuredContent" in payload:
        structured = payload["structuredContent"]
        if isinstance(structured, dict) and "result" in structured:
            return structured["result"]
        return structured

    content = payload.get("content")
    if isinstance(content, list) and content:
        block = content[0]
        if isinstance(block, dict):
            text = block.get("text")
            if isinstance(text, str):
                try:
                    return json.loads(text)
                except ValueError:
                    return text

    if "result" in payload:
        return payload["result"]
    return payload
