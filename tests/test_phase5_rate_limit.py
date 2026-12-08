"""
Phase 5 rate-limit tests.

The limiter tests use an isolated Redis key per test. The HTTP tests inject a
small token bucket so blocking and recovery are deterministic.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from redis import asyncio as aioredis
from starlette.testclient import TestClient

from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from src.mcp_server.rate_limit.limiter import RedisRateLimiter
from tests.auth_helper import MockUserService, create_test_token, get_test_token_validator

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _limiter(
    *,
    burst: int,
    per_minute: int = 60,
    write_cost: int = 2,
    redis_url: str | None = None,
    socket_timeout: float = 1.0,
) -> RedisRateLimiter:
    return RedisRateLimiter(
        redis_url or settings.redis_url,
        burst=burst,
        per_minute=per_minute,
        write_cost=write_cost,
        key_ttl_seconds=60,
        socket_timeout=socket_timeout,
    )


def _initialize_body() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "rate-limit-test", "version": "1.0"},
        },
    }


def _tool_call_body(tool_name: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": {}},
    }


@contextmanager
def _client(
    limiter: RedisRateLimiter,
    *,
    sub: str | None = None,
) -> Iterator[TestClient]:
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=limiter,
    )
    token = create_test_token(sub=sub or f"rate-limit-{uuid.uuid4()}")
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


def test_http_429_has_retry_after_and_no_session() -> None:
    """The third request in a two-token bucket must be rejected with 429."""
    limiter = _limiter(burst=2)
    with _client(limiter) as client:
        first = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
        second = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
        blocked = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)

        assert first.status_code != 429
        assert second.status_code != 429
        assert blocked.status_code == 429
        assert "mcp-session-id" not in blocked.headers
        assert int(blocked.headers["Retry-After"]) >= 1
        payload = blocked.json()
        assert payload["error"] == "rate_limited"
        assert payload["retry_after"] >= 1
        assert "Retry after" in payload["error_description"]


def test_http_request_recovers_after_retry_after() -> None:
    """After waiting for Retry-After, the same user must be allowed again."""
    limiter = _limiter(burst=1, per_minute=120)
    with _client(limiter) as client:
        allowed = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
        blocked = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)

        assert allowed.status_code != 429
        assert blocked.status_code == 429
        retry_after = int(blocked.headers["Retry-After"])

        time.sleep(retry_after + 0.1)
        recovered = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)
        assert recovered.status_code != 429


def test_write_tool_costs_two_tokens() -> None:
    """A read leaves one token, which is not enough for a two-token write."""
    limiter = _limiter(burst=2)
    with _client(limiter) as client:
        read = client.post(
            "/mcp",
            json=_tool_call_body("list_notes"),
            headers=MCP_HEADERS,
        )
        write = client.post(
            "/mcp",
            json=_tool_call_body("create_note"),
            headers=MCP_HEADERS,
        )

        assert read.status_code != 429
        assert write.status_code == 429
        assert int(write.headers["Retry-After"]) >= 1


def test_rate_limit_is_per_user() -> None:
    """One blocked user must not consume another user's bucket."""
    limiter = _limiter(burst=1)
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        rate_limiter=limiter,
    )
    token_a = create_test_token(sub=f"rate-limit-a-{uuid.uuid4()}")
    token_b = create_test_token(sub=f"rate-limit-b-{uuid.uuid4()}")

    with TestClient(app, base_url="http://testserver") as client:
        a_headers = {
            "Authorization": f"Bearer {token_a}",
            **MCP_HEADERS,
        }
        b_headers = {
            "Authorization": f"Bearer {token_b}",
            **MCP_HEADERS,
        }

        assert client.post("/mcp", json=_initialize_body(), headers=a_headers).status_code != 429
        assert client.post("/mcp", json=_initialize_body(), headers=a_headers).status_code == 429
        assert client.post("/mcp", json=_initialize_body(), headers=b_headers).status_code != 429


def test_redis_outage_fails_closed_for_writes_and_open_for_reads() -> None:
    """Redis outage policy: reject writes with 503, allow reads with a warning."""
    limiter = _limiter(
        burst=20,
        redis_url="redis://127.0.0.1:6390/0",
        socket_timeout=0.2,
    )
    with _client(limiter) as client:
        read = client.post(
            "/mcp",
            json=_tool_call_body("list_notes"),
            headers=MCP_HEADERS,
        )
        write = client.post(
            "/mcp",
            json=_tool_call_body("create_note"),
            headers=MCP_HEADERS,
        )

        assert read.status_code not in (429, 503)
        assert write.status_code == 503
        assert write.json()["error"] == "rate_limiter_unavailable"
        assert write.headers["Retry-After"] == "1"


async def test_redis_key_uses_user_id_and_expires() -> None:
    """The bucket must live at rl:{user_id}, hold state, and have a TTL."""
    limiter = _limiter(burst=2)
    user_id = f"bucket-key-{uuid.uuid4()}"
    redis_client = aioredis.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await limiter.check(user_id)
        key = f"rl:{user_id}"

        assert await redis_client.exists(key) == 1
        ttl = await redis_client.ttl(key)
        assert 0 < ttl <= limiter.key_ttl_seconds

        state = await redis_client.hgetall(key)
        assert set(state) == {"tokens", "last_refill"}
    finally:
        await redis_client.aclose()
        await limiter.reset(user_id)
        await limiter.close()


async def test_token_bucket_blocks_and_recovers() -> None:
    """Exhaust a bucket, verify denial, wait for refill, then succeed again."""
    limiter = _limiter(burst=2, per_minute=120)
    user_id = f"bucket-recovery-{uuid.uuid4()}"
    try:
        first = await limiter.check(user_id)
        second = await limiter.check(user_id)
        blocked = await limiter.check(user_id)

        assert first.allowed is True
        assert second.allowed is True
        assert blocked.allowed is False
        assert blocked.retry_after_seconds >= 1

        await asyncio.sleep(0.65)
        recovered = await limiter.check(user_id)
        assert recovered.allowed is True
    finally:
        await limiter.reset(user_id)
        await limiter.close()


async def test_token_bucket_is_isolated_per_user() -> None:
    """A full bucket for one user must not affect another user."""
    limiter = _limiter(burst=2)
    user_a = f"bucket-a-{uuid.uuid4()}"
    user_b = f"bucket-b-{uuid.uuid4()}"
    try:
        assert (await limiter.check(user_a)).allowed is True
        assert (await limiter.check(user_a)).allowed is True
        assert (await limiter.check(user_a)).allowed is False
        assert (await limiter.check(user_b)).allowed is True
    finally:
        await limiter.reset(user_a)
        await limiter.reset(user_b)
        await limiter.close()


async def test_lua_script_is_atomic_under_concurrency() -> None:
    """Concurrent checks must never spend more tokens than the bucket holds."""
    limiter = _limiter(burst=5, per_minute=60)
    user_id = f"bucket-atomic-{uuid.uuid4()}"
    try:
        decisions = await asyncio.gather(
            *(limiter.check(user_id) for _ in range(40))
        )
        allowed = sum(1 for decision in decisions if decision.allowed)
        assert allowed == 5
    finally:
        await limiter.reset(user_id)
        await limiter.close()
