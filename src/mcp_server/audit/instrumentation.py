"""
Tool-call instrumentation.

``MCPServer._handle_call_tool`` catches tool exceptions and returns an error
result, so the only place that sees both successful and failed executions is
``MCPServer.call_tool``. The global server is wrapped exactly once at import so
repeated ``create_app`` calls in tests cannot stack wrappers.

Each call produces:
* one Prometheus counter increment and a duration observation;
* one structured log line with the request ID, internal user UUID, tool,
  status, and duration (never arguments or returned content);
* one ``audit_log`` row with status ``success`` or ``error``.

Audit writes are best-effort. A database problem must not turn a successful
tool call into a client-visible failure.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from mcp.server import MCPServer

from src.mcp_server.audit.repository import AuditRepository
from src.mcp_server.observability.metrics import record_request
from src.mcp_server.shared.context import get_current_user

logger = logging.getLogger(__name__)

_INSTRUMENTED_ATTR = "_phase7_audit_instrumented"


async def _record_audit(
    tool_name: str,
    status: str,
    duration_ms: int,
) -> None:
    """Write one audit row without ever breaking the tool response."""
    user = get_current_user()
    if user is None:
        return
    try:
        await AuditRepository.record(
            user_id=user.id,
            tool_name=tool_name,
            status=status,
            duration_ms=duration_ms,
        )
    except Exception:
        logger.warning(
            "Could not write audit row",
            extra={"tool": tool_name, "status": status, "duration_ms": duration_ms},
            exc_info=True,
        )


def instrument_server(server: MCPServer) -> None:
    """Wrap ``server.call_tool`` once to observe every execution."""
    if getattr(server, _INSTRUMENTED_ATTR, False):
        return

    original_call_tool = server.call_tool

    async def audited_call_tool(
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
    ) -> Any:
        started = time.perf_counter()
        status = "success"
        try:
            result = await original_call_tool(name, arguments, context)
            if getattr(result, "is_error", False):
                status = "error"
            return result
        except BaseException:
            status = "error"
            raise
        finally:
            duration_seconds = time.perf_counter() - started
            duration_ms = max(0, int(round(duration_seconds * 1000)))

            record_request(name, status, duration_seconds)
            logger.info(
                "tool_call",
                extra={
                    "tool": name,
                    "status": status,
                    "duration_ms": duration_ms,
                },
            )
            await _record_audit(name, status, duration_ms)

    server.call_tool = audited_call_tool  # type: ignore[method-assign]
    setattr(server, _INSTRUMENTED_ATTR, True)


def extract_tool_names(payload: Any) -> list[str]:
    """
    Return the ``tools/call`` names in a JSON-RPC payload or batch.

    Used by the rate-limit path, which rejects a request before it reaches the
    tool wrapper. Batches are flattened.
    """
    if isinstance(payload, list):
        names: list[str] = []
        for item in payload:
            names.extend(extract_tool_names(item))
        return names

    if not isinstance(payload, dict) or payload.get("method") != "tools/call":
        return []

    params = payload.get("params")
    if not isinstance(params, dict):
        return []
    name = params.get("name")
    return [name] if isinstance(name, str) and name else []
