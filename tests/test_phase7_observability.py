"""
Phase 7 audit and observability tests.

Coverage:
- one audit row for successful, failed, and rate-limited tool calls;
- ``get_my_activity`` isolation, ordering, and the 1-50 limit;
- Prometheus counters, histogram, and bounded labels;
- ``/metrics`` reachable from internal networks only;
- ``/health`` dependency checks with a failing Redis;
- structured logs and request correlation IDs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from src.mcp_server.auth.users import UserService
from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from src.mcp_server.observability.json_logging import JsonFormatter
from src.mcp_server.observability.metrics import render_metrics, reset_metrics
from src.mcp_server.observability.request_context import (
    reset_request_id,
    set_request_id,
)
from src.mcp_server.rate_limit.limiter import RedisRateLimiter
from src.mcp_server.sessions.store import SessionStoreUnavailable
from src.mcp_server.shared.db import close_db, get_db_transaction
from tests.auth_helper import MockUserService, create_test_token, get_test_token_validator

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


# ==============================================================================
# Helpers
# ==============================================================================


def _initialize_body() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "phase7-test", "version": "1.0"},
        },
    }


def _tool_call_body(tool: str, arguments: dict[str, Any] | None = None, request_id: int = 2) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments or {}},
    }


def _sse_result(response: Any) -> dict[str, Any]:
    """Extract the JSON-RPC result from an SSE or JSON response."""
    for line in response.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[len("data: "):])["result"]
    return json.loads(response.text)["result"]


def _structured(result: dict[str, Any]) -> Any:
    return result.get("structuredContent", {}).get("result")


def _init_session(client: TestClient) -> str:
    response = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
    assert response.status_code == 200, response.text
    session_id = response.headers["mcp-session-id"]

    ack = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"mcp-session-id": session_id, **MCP_HEADERS},
    )
    assert ack.status_code in (200, 202)
    return session_id


def _call_tool(
    client: TestClient,
    session_id: str,
    tool: str,
    arguments: dict[str, Any] | None = None,
) -> Any:
    return client.post(
        "/mcp",
        json=_tool_call_body(tool, arguments),
        headers={"mcp-session-id": session_id, **MCP_HEADERS},
    )


@contextmanager
def _client(
    sub: str,
    *,
    limiter: RedisRateLimiter | None = None,
    session_store: Any | None = None,
    client_address: tuple[str, int] = ("10.0.0.5", 40100),
    real_users: bool = False,
) -> Iterator[TestClient]:
    token = create_test_token(sub=sub)
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=None if real_users else MockUserService(),
        rate_limiter=limiter,
        session_store=session_store,
    )
    with TestClient(
        app,
        client=client_address,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


async def _seed_async(
    sub: str,
    rows: list[tuple[str, str, int, int]],
) -> str:
    """Create a real user and deterministic audit rows, oldest first."""
    user = await UserService.get_or_create_user(
        {"sub": sub, "email": f"{sub}@example.com"}
    )
    async with get_db_transaction(user.id) as session:
        for tool_name, status, duration_ms, age_seconds in rows:
            await session.execute(
                text("""
                    INSERT INTO audit_log (user_id, tool_name, status, duration_ms, created_at)
                    VALUES (
                        :user_id,
                        :tool_name,
                        :status,
                        :duration_ms,
                        now() - make_interval(secs => :age)
                    );
                """),
                {
                    "user_id": user.id,
                    "tool_name": tool_name,
                    "status": status,
                    "duration_ms": duration_ms,
                    "age": age_seconds,
                },
            )
    return user.id


def _seed(sub: str, rows: list[tuple[str, str, int, int]]) -> str:
    async def run() -> str:
        try:
            return await _seed_async(sub, rows)
        finally:
            await close_db()

    return asyncio.run(run())


async def _audit_rows_async(user_id: str) -> list[dict[str, Any]]:
    async with get_db_transaction(user_id) as session:
        result = await session.execute(
            text("""
                SELECT tool_name, status, duration_ms
                FROM audit_log
                WHERE user_id = :user_id
                ORDER BY created_at DESC, id DESC;
            """),
            {"user_id": user_id},
        )
        return [dict(row) for row in result.mappings().all()]


def _audit_rows(user_id: str) -> list[dict[str, Any]]:
    async def run() -> list[dict[str, Any]]:
        try:
            return await _audit_rows_async(user_id)
        finally:
            await close_db()

    return asyncio.run(run())


def _metrics_text() -> str:
    return render_metrics()[0].decode("utf-8")


# ==============================================================================
# 1. Audit writes
# ==============================================================================


def test_success_and_error_tool_calls_are_audited() -> None:
    """Every execution produces one row with the right status."""
    sub = f"phase7-audit-{uuid.uuid4().hex[:8]}"
    user_id = _seed(sub, [])

    with _client(sub, real_users=True) as client:
        session_id = _init_session(client)
        ok = _call_tool(client, session_id, "ping")
        assert ok.status_code == 200
        failed = _call_tool(client, session_id, "does_not_exist")
        assert failed.status_code == 200
        assert _sse_result(failed).get("isError") is True

    rows = _audit_rows(user_id)
    by_tool = {row["tool_name"]: row for row in rows}
    assert by_tool["ping"]["status"] == "success"
    assert by_tool["does_not_exist"]["status"] == "error"
    assert all(isinstance(row["duration_ms"], int) for row in rows)


def test_rate_limited_tool_call_is_audited() -> None:
    """A 429 for a tools/call writes a rate_limited row and is counted."""
    sub = f"phase7-limited-{uuid.uuid4().hex[:8]}"
    user_id = _seed(sub, [])
    reset_metrics()

    limiter = RedisRateLimiter(
        settings.redis_url,
        burst=3,
        per_minute=1,
        write_cost=2,
        key_ttl_seconds=60,
    )
    with _client(sub, limiter=limiter, real_users=True) as client:
        session_id = _init_session(client)
        allowed = _call_tool(client, session_id, "list_notes")
        assert allowed.status_code == 200
        blocked = _call_tool(client, session_id, "ping")
        assert blocked.status_code == 429
        assert blocked.json()["error"] == "rate_limited"

    rows = _audit_rows(user_id)
    by_tool = {row["tool_name"]: row for row in rows}
    assert by_tool["list_notes"]["status"] == "success"
    assert by_tool["ping"]["status"] == "rate_limited"
    assert by_tool["ping"]["duration_ms"] == 0

    text = _metrics_text()
    assert 'mcp_rate_limited_total 1.0' in text
    assert 'mcp_requests_total{status="rate_limited",tool="ping"} 1.0' in text


# ==============================================================================
# 2. get_my_activity
# ==============================================================================


def test_get_my_activity_returns_only_own_rows_and_honours_limit() -> None:
    """User A sees A's newest rows, user B sees B's, and limit truncates."""
    sub_a = f"phase7-activity-a-{uuid.uuid4().hex[:8]}"
    sub_b = f"phase7-activity-b-{uuid.uuid4().hex[:8]}"
    _seed(
        sub_a,
        [
            ("oldest_a", "success", 1, 300),
            ("middle_a", "error", 2, 200),
            ("newest_a", "success", 3, 100),
        ],
    )
    _seed(
        sub_b,
        [
            ("old_b", "success", 4, 300),
            ("new_b", "error", 5, 100),
        ],
    )

    with _client(sub_a, real_users=True) as client:
        session_id = _init_session(client)
        response = _call_tool(client, session_id, "get_my_activity", {"limit": 2})
        assert response.status_code == 200
        result = _structured(_sse_result(response))
        assert [row["tool_name"] for row in result] == ["newest_a", "middle_a"]
        assert set(result[0]) == {"tool_name", "status", "duration_ms", "created_at"}

    with _client(sub_b, real_users=True) as client:
        session_id = _init_session(client)
        response = _call_tool(client, session_id, "get_my_activity", {"limit": 5})
        result = _structured(_sse_result(response))
        names = {row["tool_name"] for row in result}
        assert names == {"old_b", "new_b"}
        assert "newest_a" not in names


def test_get_my_activity_rejects_out_of_range_limit() -> None:
    """The documented 1-50 range is enforced."""
    sub = f"phase7-limit-{uuid.uuid4().hex[:8]}"
    _seed(sub, [])

    with _client(sub, real_users=True) as client:
        session_id = _init_session(client)
        for bad_limit in (0, 51):
            response = _call_tool(
                client,
                session_id,
                "get_my_activity",
                {"limit": bad_limit},
            )
            result = _sse_result(response)
            assert result["isError"] is False
            content = result["content"][0]["text"]
            assert "between 1 and 50" in content


# ==============================================================================
# 3. Metrics
# ==============================================================================


def test_metrics_count_requests_and_never_label_user_ids() -> None:
    """Counters and the histogram are populated without user labels."""
    reset_metrics()
    sub = f"phase7-metrics-{uuid.uuid4().hex[:8]}"

    with _client(sub) as client:
        session_id = _init_session(client)
        response = _call_tool(client, session_id, "ping")
        assert response.status_code == 200

    text = _metrics_text()
    assert 'mcp_requests_total{status="success",tool="ping"} 1.0' in text
    assert 'mcp_request_duration_seconds_count{tool="ping"} 1.0' in text
    assert "user_id" not in text


def test_metrics_count_missing_and_invalid_credentials() -> None:
    """Auth failures use a bounded reason label."""
    reset_metrics()
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    with TestClient(app) as client:
        missing = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
        invalid = client.post(
            "/mcp",
            json=_initialize_body(),
            headers={"Authorization": "Bearer not-a-token", **MCP_HEADERS},
        )
    for response in (missing, invalid):
        assert response.status_code == 401

    text = _metrics_text()
    assert 'mcp_auth_failures_total{reason="missing_token"} 1.0' in text
    assert 'mcp_auth_failures_total{reason="invalid_token"} 1.0' in text


def test_metrics_endpoint_is_internal_only() -> None:
    """/metrics requires no bearer token but rejects public peer addresses."""
    reset_metrics()
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    with TestClient(app, client=("10.1.2.3", 40100)) as internal:
        response = internal.get("/metrics")
        assert response.status_code == 200
        assert "mcp_requests_total" in response.text

    app_public = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    with TestClient(app_public, client=("8.8.8.8", 40100)) as public:
        denied = public.get("/metrics")
        assert denied.status_code == 403
        assert denied.json()["error"] == "forbidden"


# ==============================================================================
# 4. Health
# ==============================================================================


class _DownStore:
    """Session-store stand-in whose Redis probe always fails."""

    def __init__(self) -> None:
        self.closed = False

    async def ping(self) -> None:
        raise SessionStoreUnavailable("redis down")

    async def close(self) -> None:
        self.closed = True


def test_health_reports_dependency_status() -> None:
    """Healthy dependencies return 200; a failing Redis returns 503."""
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    with TestClient(app, client=("10.0.0.5", 40100)) as client:
        healthy = client.get("/health")
    assert healthy.status_code == 200, healthy.text
    assert healthy.json()["status"] == "healthy"
    assert healthy.json()["checks"] == {"postgres": "ok", "redis": "ok"}

    store = _DownStore()
    app_degraded = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        session_store=store,
    )
    with TestClient(app_degraded, client=("10.0.0.5", 40100)) as client:
        degraded = client.get("/health")
    assert degraded.status_code == 503
    assert degraded.json()["status"] == "degraded"
    assert degraded.json()["checks"] == {"postgres": "ok", "redis": "error"}
    assert store.closed is True


# ==============================================================================
# 5. Structured logging and request IDs
# ==============================================================================


def test_tool_logs_carry_structured_fields(caplog: pytest.LogCaptureFixture) -> None:
    """The instrumentation log has tool, status, duration, and request ID."""
    sub = f"phase7-log-{uuid.uuid4().hex[:8]}"
    caplog.set_level(logging.INFO, logger="src.mcp_server.audit.instrumentation")

    with _client(sub) as client:
        session_id = _init_session(client)
        response = _call_tool(client, session_id, "ping")
        assert response.status_code == 200
        request_id = response.headers.get(settings.request_id_header)
        assert request_id and re.fullmatch(r"[0-9a-f]{32}", request_id)

    records = [
        record for record in caplog.records if record.getMessage() == "tool_call"
    ]
    assert records
    record = records[-1]
    assert record.tool == "ping"
    assert record.status == "success"
    assert isinstance(record.duration_ms, int)


def test_json_formatter_emits_correlation_and_structured_fields() -> None:
    """The formatter serialises only the documented fields."""
    token = set_request_id("req-abc")
    try:
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="tool_call",
            args=(),
            exc_info=None,
        )
        record.tool = "ping"
        record.status = "success"
        record.duration_ms = 7
        record.user_id = "11111111-1111-1111-1111-111111111111"
        payload = json.loads(JsonFormatter().format(record))
    finally:
        reset_request_id(token)

    assert payload["request_id"] == "req-abc"
    assert payload["tool"] == "ping"
    assert payload["status"] == "success"
    assert payload["duration_ms"] == 7
    assert payload["user_id"] == "11111111-1111-1111-1111-111111111111"
    assert "arguments" not in payload
    assert "content" not in payload
