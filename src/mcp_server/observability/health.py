"""
Dependency-backed health checks and runtime gauge refresh.

``GET /health`` is public and reports the two hard dependencies separately so
an operator can tell a database outage from a Redis outage. The endpoint stays
fast: each probe is bounded by ``HEALTH_CHECK_TIMEOUT_SECONDS`` and the two run
concurrently.
"""

from __future__ import annotations

import asyncio
from typing import Any

from redis import asyncio as aioredis
from redis.exceptions import RedisError
from sqlalchemy import text

from src.mcp_server.config import settings
from src.mcp_server.observability.metrics import (
    set_active_sessions,
    set_db_pool_in_use,
)
from src.mcp_server.shared import db as db_module


async def _check_postgres() -> bool:
    """Return True when a trivial query succeeds."""
    engine = db_module.get_engine_if_initialized()
    if engine is None:
        return False
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _check_redis(session_store: Any | None) -> bool:
    """Return True when Redis answers PING through the shared session store."""
    try:
        if session_store is not None and hasattr(session_store, "ping"):
            await session_store.ping()
            return True

        client = aioredis.Redis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=settings.health_check_timeout_seconds,
            socket_timeout=settings.health_check_timeout_seconds,
        )
        try:
            await client.ping()
        finally:
            close = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close is not None:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
        return True
    except (RedisError, OSError, asyncio.TimeoutError):
        return False
    except Exception:
        return False


async def _bounded(coro: Any, timeout: float) -> bool:
    """Run one probe with a hard timeout and convert any failure to False."""
    try:
        return bool(await asyncio.wait_for(coro, timeout=timeout))
    except Exception:
        return False


async def check_health(session_store: Any | None = None) -> tuple[dict[str, Any], int]:
    """Return the health payload and the HTTP status code to use."""
    timeout = settings.health_check_timeout_seconds
    postgres_ok, redis_ok = await asyncio.gather(
        _bounded(_check_postgres(), timeout),
        _bounded(_check_redis(session_store), timeout),
    )

    healthy = postgres_ok and redis_ok
    payload = {
        "status": "healthy" if healthy else "degraded",
        "service": "remote-multi-tenant-mcp-server",
        "phase": "Phase 7 - Audit & Observability",
        "checks": {
            "postgres": "ok" if postgres_ok else "error",
            "redis": "ok" if redis_ok else "error",
        },
    }
    return payload, 200 if healthy else 503


def refresh_runtime_gauges(session_manager: Any | None = None) -> None:
    """Refresh gauges that are cheap to read at scrape time."""
    if session_manager is not None:
        count = getattr(session_manager, "active_session_count", None)
        if isinstance(count, int):
            set_active_sessions(count)

    engine = db_module.get_engine_if_initialized()
    if engine is None:
        return
    try:
        set_db_pool_in_use(int(engine.pool.checkedout()))
    except Exception:
        # A pool implementation without checkedout() must never break scraping.
        pass
