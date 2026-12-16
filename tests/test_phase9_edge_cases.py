"""
Phase 9 edge-case tests for middleware, observability, sessions, and tools.

Coverage:
- notes/tasks input validation and repository/service compatibility;
- AuthMiddleware helpers (request cost, body buffering, replay), generic token
  and identity failures, payload limits, rate-limit fail-closed reads, and
  audit failure tolerance;
- health probe fallbacks and runtime gauge refresh;
- metrics endpoint disablement and network filtering;
- Redis session store error translation, multi-page owner scans, close paths,
  and session manager admission/adoption limits.
"""

from __future__ import annotations

import asyncio
from datetime import date
import json
from types import SimpleNamespace
import uuid
from typing import Any

import pytest
from starlette.testclient import TestClient

from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, LATEST_HANDSHAKE_VERSION
from redis.exceptions import ConnectionError as RedisConnectionError

from src.mcp_server.auth import middleware as middleware_module
from src.mcp_server.auth.middleware import (
    AuthMiddleware,
    _RequestBodyTooLarge,
    _read_request_body,
    _replay_receive,
    _request_cost,
)
from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from src.mcp_server.notes.repository import NotesRepository
from src.mcp_server.notes.service import NotesService
from src.mcp_server.observability import health as health_module
from src.mcp_server.observability.routes import (
    _allowed_networks,
    _client_is_internal,
)
from src.mcp_server.rate_limit.limiter import RateLimiterUnavailable
from src.mcp_server.sessions import manager as manager_module
from src.mcp_server.sessions.manager import _RestoredSession
from src.mcp_server.sessions.store import RedisSessionStore, SessionStoreUnavailable
from src.mcp_server.shared.db import close_db
from src.mcp_server.tasks.repository import TasksRepository
from src.mcp_server.tasks.service import TasksService
from tests.auth_helper import (
    MockUserService,
    create_test_token,
    get_test_token_validator,
)

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


# ==============================================================================
# 1. Notes / Tasks validation, services, and repository date handling
# ==============================================================================


def _init_session(client: TestClient) -> str:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "phase9-validation", "version": "1.0"},
            },
        },
        headers=MCP_HEADERS,
    )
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
    name: str,
    arguments: dict[str, Any],
    request_id: int,
) -> Any:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={"mcp-session-id": session_id, **MCP_HEADERS},
    )
    assert response.status_code == 200, response.text
    data_line = next(
        (line for line in response.text.splitlines() if line.startswith("data: ")),
        None,
    )
    payload = json.loads(data_line[6:] if data_line else response.text)
    result = payload["result"]
    if "structuredContent" in result:
        structured = result["structuredContent"]
        return structured.get("result", structured)
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return text


def test_notes_and_tasks_validation_branches() -> None:
    """Every documented tool validation branch returns a safe error value."""
    sub = f"phase9-tools-{uuid.uuid4().hex[:8]}"
    app = create_app(
        token_validator=get_test_token_validator(),
    )
    token = create_test_token(sub=sub)
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        session_id = _init_session(client)
        req = iter(range(100, 200))

        assert "error" in _call_tool(
            client, session_id, "create_note", {"title": "   "}, next(req)
        )
        assert "error" in _call_tool(
            client, session_id, "create_note", {"title": "x" * 201}, next(req)
        )
        assert "error" in _call_tool(
            client,
            session_id,
            "create_note",
            {"title": "ok", "content": "x" * 10001},
            next(req),
        )
        created = _call_tool(
            client,
            session_id,
            "create_note",
            {"title": "  padded title  ", "content": "content"},
            next(req),
        )
        assert isinstance(created, dict) and created.get("id")

        assert "error" in _call_tool(
            client,
            session_id,
            "list_notes",
            {"query": "x" * 101},
            next(req),
        )
        notes = _call_tool(
            client,
            session_id,
            "list_notes",
            {"query": "padded", "limit": 0},
            next(req),
        )
        assert isinstance(notes, list) and len(notes) == 1
        assert notes[0]["title"] == "padded title"

        assert _call_tool(client, session_id, "get_note", {"id": "bad-id"}, next(req)) == "Not found"
        assert _call_tool(client, session_id, "delete_note", {"id": "bad-id"}, next(req)) == "Not found"

        assert "error" in _call_tool(
            client, session_id, "add_task", {"title": ""}, next(req)
        )
        assert "error" in _call_tool(
            client, session_id, "add_task", {"title": "y" * 201}, next(req)
        )
        assert "error" in _call_tool(
            client,
            session_id,
            "add_task",
            {"title": "bad date", "due_date": "2026-02-30"},
            next(req),
        )
        task = _call_tool(
            client, session_id, "add_task", {"title": "no due date"}, next(req)
        )
        assert isinstance(task, dict) and task.get("id") and task["due_date"] is None

        assert "error" in _call_tool(
            client,
            session_id,
            "list_tasks",
            {"status": "blocked"},
            next(req),
        )
        completed = _call_tool(
            client, session_id, "complete_task", {"id": task["id"]}, next(req)
        )
        assert completed == {"id": task["id"], "status": "done"}
        done_tasks = _call_tool(
            client, session_id, "list_tasks", {"status": "done", "limit": 1000}, next(req)
        )
        assert any(item["id"] == task["id"] for item in done_tasks)
        assert _call_tool(
            client, session_id, "complete_task", {"id": "not-a-uuid"}, next(req)
        ) == "Not found"


def test_service_modules_reexport_repositories_and_accept_date_objects() -> None:
    """Backwards-compatible service aliases remain importable; date inputs work."""
    assert NotesService is NotesRepository
    assert TasksService is TasksRepository

    async def run() -> None:
        sub = f"phase9-repo-date-{uuid.uuid4().hex[:8]}"
        try:
            user = await middleware_module.UserService.get_or_create_user(
                {"sub": sub, "email": f"{sub}@example.com"}
            )
            task = await TasksRepository.add_task(
                user.id,
                "dated task",
                due_date=date(2026, 12, 31),
            )
            assert task["due_date"] == "2026-12-31"
            rows = await TasksRepository.list_tasks(user.id, status="open", limit=5)
            assert any(row["id"] == task["id"] for row in rows)
        finally:
            await close_db()

    asyncio.run(run())


# ==============================================================================
# 2. AuthMiddleware helpers and edge cases
# ==============================================================================


def _receive_from(messages: list[dict[str, Any]]):
    queue = list(messages)

    async def receive() -> dict[str, Any]:
        if queue:
            return queue.pop(0)
        return {"type": "http.disconnect"}

    return receive


@pytest.mark.asyncio
async def test_request_cost_helpers_handle_batches_and_bad_bodies() -> None:
    """Rate-limit cost parsing handles batches, malformed JSON, and unknown tools."""
    assert middleware_module._json_rpc_cost("not-a-dict", 2) == (1, False)
    assert middleware_module._json_rpc_cost({"method": "initialize"}, 2) == (1, False)
    assert middleware_module._json_rpc_cost(
        {"method": "tools/call", "params": "bad"}, 2
    ) == (1, False)
    assert middleware_module._json_rpc_cost(
        {"method": "tools/call", "params": {"name": "list_notes"}}, 2
    ) == (1, False)
    assert middleware_module._json_rpc_cost(
        {"method": "tools/call", "params": {"name": "create_note"}}, 2
    ) == (2, True)
    assert middleware_module._json_rpc_cost(
        [
            {"method": "tools/call", "params": {"name": "list_notes"}},
            {"method": "tools/call", "params": {"name": "delete_note"}},
        ],
        3,
    ) == (4, True)

    assert _request_cost(b"{not json", 2) == (1, False)
    assert _request_cost(b"\xff\xfe", 2) == (1, False)
    assert _request_cost(
        json.dumps(
            {"method": "tools/call", "params": {"name": "add_task"}}
        ).encode("utf-8"),
        2,
    ) == (2, True)


@pytest.mark.asyncio
async def test_read_request_body_and_replay() -> None:
    """Body buffering handles chunks, disconnects, other messages, and limits."""
    body = await _read_request_body(
        _receive_from(
            [
                {"type": "http.request", "body": b"ab", "more_body": True},
                {"type": "http.weird"},
                {"type": "http.request", "body": b"cd", "more_body": False},
            ]
        ),
        10,
    )
    assert body == b"abcd"

    disconnected = await _read_request_body(
        _receive_from([{"type": "http.disconnect"}]),
        10,
    )
    assert disconnected == b""

    with pytest.raises(_RequestBodyTooLarge):
        await _read_request_body(
            _receive_from(
                [{"type": "http.request", "body": b"0123456789", "more_body": False}]
            ),
            5,
        )

    original = _receive_from(
        [{"type": "http.request", "body": b"original", "more_body": False}]
    )
    replay = _replay_receive(b"buffered", original)
    assert await replay() == {
        "type": "http.request",
        "body": b"buffered",
        "more_body": False,
    }
    assert await replay() == {
        "type": "http.request",
        "body": b"original",
        "more_body": False,
    }


class _ExplodingValidator:
    def validate_token(self, _token: str) -> dict[str, Any]:
        raise RuntimeError("validator exploded")


class _ExplodingUserService:
    async def get_or_create_user(self, _claims: dict[str, Any]) -> Any:
        raise RuntimeError("identity store exploded")


def test_middleware_generic_validator_and_identity_failures() -> None:
    """Unexpected validator and identity errors fail closed with generic JSON."""
    app = create_app(
        token_validator=_ExplodingValidator(),  # type: ignore[arg-type]
        user_service=MockUserService(),
    )
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "phase9", "version": "1.0"},
        },
    }
    with TestClient(app, base_url="http://testserver") as client:
        bad_scheme = client.post(
            "/mcp",
            json=body,
            headers={"Authorization": "Basic abc", **MCP_HEADERS},
        )
        assert bad_scheme.status_code == 401
        assert bad_scheme.json()["error"] == "unauthorized"

        verification = client.post(
            "/mcp",
            json=body,
            headers={"Authorization": "Bearer token", **MCP_HEADERS},
        )
        assert verification.status_code == 401
        assert verification.json()["error"] == "invalid_token"
        assert verification.json()["error_description"] == "Token verification failed"

    app_identity = create_app(
        token_validator=get_test_token_validator(),
        user_service=_ExplodingUserService(),  # type: ignore[arg-type]
    )
    token = create_test_token(sub=f"phase9-identity-{uuid.uuid4().hex[:8]}")
    with TestClient(
        app_identity,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        identity = client.post("/mcp", json=body, headers=MCP_HEADERS)
    assert identity.status_code == 500
    assert identity.json()["error"] == "server_error"


def test_middleware_rejects_oversized_content_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fast Content-Length check returns 413 before authentication."""
    monkeypatch.setattr(settings, "max_request_bytes", 32)
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    with TestClient(app, base_url="http://testserver") as client:
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
            headers=MCP_HEADERS,
        )
    assert response.status_code == 413
    assert response.json()["error"] == "payload_too_large"


def _http_scope(
    path: str,
    *,
    method: str = "POST",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": headers or [],
        "client": ("10.0.0.1", 40000),
        "server": ("testserver", 80),
        "state": {},
    }


async def _invoke_asgi(
    app: Any,
    scope: dict[str, Any],
    messages: list[dict[str, Any]],
) -> tuple[int | None, dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, _receive_from(messages), send)
    status = sent[0]["status"] if sent and sent[0]["type"] == "http.response.start" else None
    body = b"".join(message.get("body", b"") for message in sent)
    payload = json.loads(body) if body else {}
    return status, payload


@pytest.mark.asyncio
async def test_middleware_streamed_body_limit_and_reraises_other_value_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Streamed bodies over the limit return 413; unrelated ValueErrors propagate."""
    monkeypatch.setattr(settings, "max_request_bytes", 8)
    token = create_test_token(sub=f"phase9-stream-{uuid.uuid4().hex[:8]}")
    headers = [(b"authorization", f"Bearer {token}".encode("ascii"))]

    async def never_called(_scope: Any, _receive: Any, _send: Any) -> None:
        raise AssertionError("app must not be called for an oversized buffered body")

    middleware = AuthMiddleware(
        never_called,
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=SimpleNamespace(write_cost=2),  # type: ignore[arg-type]
    )
    status, payload = await _invoke_asgi(
        middleware,
        _http_scope("/mcp", headers=headers),
        [{"type": "http.request", "body": b"0123456789", "more_body": False}],
    )
    assert status == 413 and payload["error"] == "payload_too_large"

    async def consume(_scope: Any, receive: Any, _send: Any) -> None:
        while True:
            message = await receive()
            if message["type"] == "http.disconnect" or not message.get("more_body"):
                break

    middleware = AuthMiddleware(
        consume,
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=SimpleNamespace(write_cost=2),  # type: ignore[arg-type]
    )
    status, payload = await _invoke_asgi(
        middleware,
        _http_scope("/other", headers=headers),
        [{"type": "http.request", "body": b"0123456789", "more_body": False}],
    )
    assert status == 413 and payload["error"] == "payload_too_large"

    async def explode(_scope: Any, _receive: Any, _send: Any) -> None:
        raise ValueError("boom")

    middleware = AuthMiddleware(
        explode,
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=SimpleNamespace(write_cost=2),  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="boom"):
        await _invoke_asgi(
            middleware,
            _http_scope("/other", headers=headers),
            [{"type": "http.request", "body": b"x", "more_body": False}],
        )

    # A malformed Content-Length is ignored and authentication still runs.
    middleware = AuthMiddleware(
        explode,
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=SimpleNamespace(write_cost=2),  # type: ignore[arg-type]
    )
    status, payload = await _invoke_asgi(
        middleware,
        _http_scope("/mcp", headers=[(b"content-length", b"bad")]),
        [],
    )
    assert status == 401 and payload["error"] == "unauthorized"


class _UnavailableLimiter:
    write_cost = 2

    def __init__(self) -> None:
        self.closed = False

    async def check(self, _user_id: str, *, cost: int = 1) -> Any:
        raise RateLimiterUnavailable("redis down")

    async def close(self) -> None:
        self.closed = True


class _BlockedLimiter:
    write_cost = 2

    async def check(self, _user_id: str, *, cost: int = 1) -> Any:
        return SimpleNamespace(allowed=False, retry_after_seconds=0, remaining=0)

    async def close(self) -> None:
        return None


def test_middleware_reads_fail_closed_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """With fail-open reads disabled, a Redis outage rejects read tools too."""
    monkeypatch.setattr(settings, "rate_limit_fail_open_reads", False)
    limiter = _UnavailableLimiter()
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=limiter,  # type: ignore[arg-type]
    )
    token = create_test_token(sub=f"phase9-unavailable-{uuid.uuid4().hex[:8]}")
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_notes", "arguments": {}},
            },
            headers=MCP_HEADERS,
        )
    assert response.status_code == 503
    assert response.json()["error"] == "rate_limiter_unavailable"
    assert response.headers["Retry-After"] == "1"
    assert limiter.closed is True


def test_middleware_429_tolerates_audit_write_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed rate-limit audit insert must not change the 429 response."""

    async def fail_record_many(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("audit database down")

    monkeypatch.setattr(
        middleware_module.AuditRepository,
        "record_many",
        staticmethod(fail_record_many),
    )
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=_BlockedLimiter(),  # type: ignore[arg-type]
    )
    token = create_test_token(sub=f"phase9-blocked-{uuid.uuid4().hex[:8]}")
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ping", "arguments": {}},
            },
            headers=MCP_HEADERS,
        )
    assert response.status_code == 429
    assert response.json()["error"] == "rate_limited"
    assert response.headers["Retry-After"] == "1"
    assert response.headers["X-RateLimit-Remaining"] == "0"


# ==============================================================================
# 3. Health probes and observability routes
# ==============================================================================


class _FakeRedisClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.closed = False

    async def ping(self) -> bool:
        if self.fail:
            raise OSError("redis down")
        return True

    async def aclose(self) -> None:
        self.closed = True


class _SyncCloseRedisClient:
    def __init__(self) -> None:
        self.closed = False

    async def ping(self) -> bool:
        return True

    def close(self) -> None:
        self.closed = True


class _NoCloseRedisClient:
    async def ping(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_health_probe_fallback_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Health probes convert missing engines and Redis errors to False."""
    monkeypatch.setattr(
        health_module.db_module,
        "get_engine_if_initialized",
        lambda: None,
    )
    assert await health_module._check_postgres() is False

    async def ok() -> bool:
        return True

    assert await health_module._bounded(ok(), 1.0) is True

    async def slow() -> bool:
        await asyncio.sleep(1.0)
        return True

    assert await health_module._bounded(slow(), 0.01) is False

    for client, expected in [
        (_FakeRedisClient(), True),
        (_FakeRedisClient(fail=True), False),
        (_SyncCloseRedisClient(), True),
        (_NoCloseRedisClient(), True),
    ]:
        monkeypatch.setattr(
            health_module.aioredis,
            "Redis",
            SimpleNamespace(from_url=lambda *_args, _client=client, **_kwargs: _client),
        )
        assert await health_module._check_redis(None) is expected

    class _GoodStore:
        async def ping(self) -> None:
            return None

    class _BadStore:
        async def ping(self) -> None:
            raise SessionStoreUnavailable("redis down")

    assert await health_module._check_redis(_GoodStore()) is True
    assert await health_module._check_redis(_BadStore()) is False

    monkeypatch.setattr(
        health_module.db_module,
        "get_engine_if_initialized",
        lambda: None,
    )
    payload, status_code = await health_module.check_health(_BadStore())
    assert status_code == 503
    assert payload["status"] == "degraded"
    assert payload["checks"] == {"postgres": "error", "redis": "error"}


def test_runtime_gauge_refresh_tolerates_missing_or_failing_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gauge refresh reads active sessions and ignores missing/broken pools."""
    health_module.refresh_runtime_gauges(None)

    class _FailingPool:
        def checkedout(self) -> int:
            raise RuntimeError("pool cannot report")

    monkeypatch.setattr(
        health_module.db_module,
        "get_engine_if_initialized",
        lambda: SimpleNamespace(pool=_FailingPool()),
    )
    manager = SimpleNamespace(active_session_count=4)
    health_module.refresh_runtime_gauges(manager)

    monkeypatch.setattr(
        health_module.db_module,
        "get_engine_if_initialized",
        lambda: SimpleNamespace(pool=SimpleNamespace(checkedout=lambda: 7)),
    )
    health_module.refresh_runtime_gauges(SimpleNamespace(active_session_count="not-int"))


def test_metrics_network_filter_and_disabled_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid CIDRs are ignored, non-IP peers are rejected, and disabling returns 404."""
    monkeypatch.setattr(
        settings,
        "metrics_allowed_networks",
        "not-a-cidr, ,10.0.0.0/8, 127.0.0.1",
    )
    networks = _allowed_networks()
    assert len(networks) == 2

    assert _client_is_internal(SimpleNamespace(client=None)) is False
    assert _client_is_internal(SimpleNamespace(client=SimpleNamespace(host=""))) is False
    assert _client_is_internal(SimpleNamespace(client=SimpleNamespace(host="testclient"))) is False
    assert _client_is_internal(SimpleNamespace(client=SimpleNamespace(host="10.1.2.3"))) is True

    monkeypatch.setattr(settings, "metrics_enabled", False)
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    with TestClient(app, client=("10.0.0.1", 40100)) as client:
        response = client.get("/metrics")
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


# ==============================================================================
# 4. Sessions store and manager edge cases
# ==============================================================================


def test_session_store_constructor_validation_and_close_paths() -> None:
    """Constructor guards are enforced and close handles sync/no-op clients."""
    with pytest.raises(ValueError):
        RedisSessionStore(settings.redis_url, ttl_seconds=0)
    with pytest.raises(ValueError):
        RedisSessionStore(settings.redis_url, max_events=0)

    async def run() -> None:
        store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=5)
        await store.close()

        sync_client = _SyncCloseRedisClient()
        store._client = sync_client  # type: ignore[assignment]
        store._touch_script = None
        await store.close()
        assert sync_client.closed is True
        assert store._client is None

        no_close = _NoCloseRedisClient()
        store._client = no_close  # type: ignore[assignment]
        await store.close()
        assert store._client is None

    asyncio.run(run())


def test_session_store_translates_redis_errors() -> None:
    """Every store operation maps Redis client errors to SessionStoreUnavailable."""

    class _FailingRedis:
        def pipeline(self, transaction: bool = True) -> Any:
            raise RedisConnectionError("down")

        async def incr(self, _key: str) -> int:
            raise RedisConnectionError("down")

        async def delete(self, *_keys: str) -> int:
            raise RedisConnectionError("down")

        async def hgetall(self, _key: str) -> dict[str, str]:
            raise RedisConnectionError("down")

        async def ttl(self, _key: str) -> int:
            raise RedisConnectionError("down")

        async def ping(self) -> bool:
            raise RedisConnectionError("down")

        async def scan(self, **_kwargs: Any) -> tuple[int, list[str]]:
            raise RedisConnectionError("down")

        async def zrangebyscore(self, *_args: Any) -> list[str]:
            raise RedisConnectionError("down")

    async def fail_script(*_args: Any, **_kwargs: Any) -> int:
        raise RedisConnectionError("down")

    async def run() -> None:
        store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=5)
        store._client = _FailingRedis()  # type: ignore[assignment]
        store._touch_script = fail_script  # type: ignore[assignment]

        with pytest.raises(SessionStoreUnavailable):
            await store.create("s1", "u1")
        with pytest.raises(SessionStoreUnavailable):
            await store.validate_and_touch("s1", "u1")
        with pytest.raises(SessionStoreUnavailable):
            await store.get("s1")
        with pytest.raises(SessionStoreUnavailable):
            await store.delete("s1")
        with pytest.raises(SessionStoreUnavailable):
            await store.ttl("s1")
        with pytest.raises(SessionStoreUnavailable):
            await store.ping()
        with pytest.raises(SessionStoreUnavailable):
            await store.delete_all_for_user("u1")
        event_store = store.event_store("s1")
        with pytest.raises(SessionStoreUnavailable):
            await event_store.store_event("_GET_stream", None)
        with pytest.raises(SessionStoreUnavailable):
            await event_store.replay_events_after("1:_GET_stream", lambda _m: None)  # type: ignore[arg-type]

        # Malformed cursors return None before touching Redis.
        assert await event_store.replay_events_after("bad", lambda _m: None) is None  # type: ignore[arg-type]
        assert await event_store.replay_events_after("abc:stream", lambda _m: None) is None  # type: ignore[arg-type]

    asyncio.run(run())


def test_session_store_delete_all_for_user_scans_all_pages() -> None:
    """Owner deletion walks SCAN pages, skips other users, and deletes all keys."""

    class _ScanRedis:
        def __init__(self) -> None:
            self.deleted: list[tuple[str, ...]] = []

        async def scan(self, *, cursor: int, match: str, count: int) -> tuple[int, list[str]]:
            if cursor == 0:
                return 7, ["session:one", "session:two"]
            return 0, ["session:three"]

        async def hget(self, key: str, field: str) -> str | None:
            return {
                "session:one": "u1",
                "session:two": "u2",
                "session:three": "u1",
            }.get(key)

        async def delete(self, *keys: str) -> int:
            self.deleted.append(tuple(keys))
            return len(keys)

    async def run() -> None:
        store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=5)
        client = _ScanRedis()
        store._client = client  # type: ignore[assignment]
        deleted = await store.delete_all_for_user("u1")
        assert deleted == 2
        assert ("session:one", "events:one", "events:one:seq") in client.deleted
        assert ("session:three", "events:three", "events:three:seq") in client.deleted
        assert all("session:two" not in keys for keys in client.deleted)

    asyncio.run(run())


def _initialize_body() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "phase9-session", "version": "1.0"},
        },
    }


def test_session_manager_initialization_state_helpers() -> None:
    """Initialize-state extraction handles invalid payloads and version fallback."""
    assert manager_module._load_client_params(None) is None
    assert manager_module._load_client_params("not json") is None
    assert manager_module._load_client_params('["list"]') is None
    assert manager_module._load_client_params('{"clientInfo": {}}') == {"clientInfo": {}}

    assert manager_module.RedisStreamableHTTPSessionManager._initialize_state_from_scope(
        {"state": {}}
    ) == _RestoredSession()
    assert manager_module.RedisStreamableHTTPSessionManager._initialize_state_from_scope(
        {"state": {"jsonrpc_payload": ["batch"]}}
    ) == _RestoredSession()
    assert manager_module.RedisStreamableHTTPSessionManager._initialize_state_from_scope(
        {"state": {"jsonrpc_payload": {"method": "tools/list"}}}
    ) == _RestoredSession()
    assert manager_module.RedisStreamableHTTPSessionManager._initialize_state_from_scope(
        {
            "state": {
                "jsonrpc_payload": {
                    "method": "initialize",
                    "params": "not-a-dict",
                }
            }
        }
    ) == _RestoredSession()

    supported = next(iter(HANDSHAKE_PROTOCOL_VERSIONS))
    restored = manager_module.RedisStreamableHTTPSessionManager._initialize_state_from_scope(
        {
            "state": {
                "jsonrpc_payload": {
                    "method": "initialize",
                    "params": {"protocolVersion": supported, "clientInfo": {"name": "x"}},
                }
            }
        }
    )
    assert restored.protocol_version == supported
    assert restored.client_params == {"protocolVersion": supported, "clientInfo": {"name": "x"}}

    fallback = manager_module.RedisStreamableHTTPSessionManager._initialize_state_from_scope(
        {
            "state": {
                "jsonrpc_payload": {
                    "method": "initialize",
                    "params": {"protocolVersion": "1999-01-01"},
                }
            }
        }
    )
    assert fallback.protocol_version == LATEST_HANDSHAKE_VERSION


def test_session_manager_refuses_new_session_at_limit() -> None:
    """Opening a session while at max_sessions returns a 503 JSON-RPC error."""
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
    )
    token = create_test_token(sub=f"phase9-limit-{uuid.uuid4().hex[:8]}")
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        client.app.state.session_manager.max_sessions = 0  # type: ignore[union-attr]
        response = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
    assert response.status_code == 503
    assert "Too many open sessions" in response.text


def test_session_manager_refuses_adoption_at_limit() -> None:
    """A valid Redis session cannot be adopted when max_sessions is reached."""
    import redis

    sub = f"phase9-adopt-limit-{uuid.uuid4().hex[:8]}"
    validator = get_test_token_validator()
    token = create_test_token(sub=sub)
    headers = {"Authorization": f"Bearer {token}"}
    raw = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    session_id: str | None = None

    app_one = create_app(token_validator=validator, user_service=MockUserService())
    app_two = create_app(token_validator=validator, user_service=MockUserService())
    try:
        with TestClient(app_one, base_url="http://testserver", headers=headers) as first:
            init = first.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
            assert init.status_code == 200
            session_id = init.headers["mcp-session-id"]

        with TestClient(app_two, base_url="http://testserver", headers=headers) as second:
            second.app.state.session_manager.max_sessions = 0  # type: ignore[union-attr]
            rejected = second.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert rejected.status_code == 503
            assert "Too many open sessions" in rejected.text
    finally:
        if session_id:
            raw.delete(
                f"session:{session_id}",
                f"events:{session_id}",
                f"events:{session_id}:seq",
            )
        raw.close()


class _BrokenSessionStore:
    def __init__(self, *, mode: str) -> None:
        self.mode = mode

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def validate_and_touch(self, _session_id: str, _user_id: str) -> bool:
        if self.mode == "validate_error":
            raise SessionStoreUnavailable("redis down")
        return False

    async def get(self, _session_id: str) -> dict[str, str] | None:
        if self.mode == "get_error":
            raise SessionStoreUnavailable("redis down")
        return None

    async def delete(self, _session_id: str) -> None:
        return None

    async def delete_all_for_user(self, _user_id: str) -> int:
        return 0


@pytest.mark.parametrize(
    ("mode", "expected_text"),
    [
        ("validate_error", "Session store unavailable"),
        ("get_error", "Session store unavailable"),
        ("missing", "Session not found"),
    ],
)
def test_session_manager_store_failure_and_missing_session(
    mode: str,
    expected_text: str,
) -> None:
    """Validation/get outages return 503; unknown sessions return 404."""
    store = _BrokenSessionStore(mode=mode)
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        session_store=store,  # type: ignore[arg-type]
    )
    token = create_test_token(sub=f"phase9-broken-{mode}-{uuid.uuid4().hex[:8]}")
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers={"mcp-session-id": "missing-session-id", **MCP_HEADERS},
        )
    assert response.status_code == (503 if mode != "missing" else 404)
    assert expected_text in response.text
