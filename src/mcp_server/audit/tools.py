"""
``get_my_activity`` MCP tool.

TRD section 7 defines the input as ``limit`` (1 to 50, default 20) and each row
as ``{tool_name, status, duration_ms, created_at}``. The query is scoped by the
authenticated internal user ID and is additionally protected by RLS.
"""

from __future__ import annotations

from typing import Any

from mcp.server import MCPServer

from src.mcp_server.audit.repository import AuditRepository
from src.mcp_server.shared.context import get_current_user_id


def register_audit_tools(server: MCPServer) -> None:
    """Register the read-only activity tool."""

    @server.tool(
        name="get_my_activity",
        description="Review your own recent tool executions (limit 1-50, default 20).",
    )
    async def get_my_activity(limit: int = 20) -> list[dict[str, Any]] | dict[str, str]:
        """Return the caller's newest audit rows."""
        if not isinstance(limit, int) or not (1 <= limit <= 50):
            return {"error": "Invalid input: limit must be between 1 and 50"}

        return await AuditRepository.list_for_user(get_current_user_id(), limit=limit)
