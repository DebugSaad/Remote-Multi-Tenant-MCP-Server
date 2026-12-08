"""
Redis token-bucket rate limiter.

Each user has one Redis hash at ``rl:{user_id}``. Refill, check, and consume
happen inside a single Lua script so concurrent requests cannot overspend the
bucket. Redis server time is used so multiple app instances stay consistent.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass

from redis import asyncio as aioredis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


# KEYS[1] = rl:{user_id}
# ARGV[1] = burst capacity
# ARGV[2] = refill rate in tokens per second
# ARGV[3] = token cost for this request
# ARGV[4] = key expiry in milliseconds
# Returns {allowed (0/1), retry_after_ms, remaining_tokens}
_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local burst = tonumber(ARGV[1])
local refill_per_second = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local ttl_ms = tonumber(ARGV[4])

local time_parts = redis.call("TIME")
local now_ms = tonumber(time_parts[1]) * 1000 + math.floor(tonumber(time_parts[2]) / 1000)

local data = redis.call("HMGET", key, "tokens", "last_refill")
local tokens = tonumber(data[1])
local last_refill = tonumber(data[2])

if tokens == nil or last_refill == nil then
    tokens = burst
    last_refill = now_ms
end

local elapsed_ms = now_ms - last_refill
if elapsed_ms < 0 then
    elapsed_ms = 0
end
tokens = math.min(burst, tokens + (elapsed_ms / 1000.0) * refill_per_second)

local allowed = 0
local retry_after_ms = 0
if tokens >= cost then
    tokens = tokens - cost
    allowed = 1
else
    retry_after_ms = math.ceil(((cost - tokens) / refill_per_second) * 1000)
end

redis.call(
    "HSET",
    key,
    "tokens",
    tostring(tokens),
    "last_refill",
    tostring(now_ms)
)
redis.call("PEXPIRE", key, ttl_ms)

return {allowed, retry_after_ms, math.floor(tokens)}
"""


class RateLimiterUnavailable(RuntimeError):
    """Raised when Redis cannot answer a rate-limit check."""


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of one token-bucket check."""

    allowed: bool
    remaining: int
    retry_after_seconds: int = 0


class RedisRateLimiter:
    """Atomic Redis token bucket keyed by internal user ID."""

    def __init__(
        self,
        redis_url: str,
        *,
        burst: int,
        per_minute: int,
        write_cost: int = 2,
        key_ttl_seconds: int = 600,
        socket_timeout: float = 1.0,
    ) -> None:
        if burst < 1:
            raise ValueError("burst must be at least 1")
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        if write_cost < 1:
            raise ValueError("write_cost must be at least 1")

        self.redis_url = redis_url
        self.burst = burst
        self.per_minute = per_minute
        self.refill_per_second = per_minute / 60.0
        self.write_cost = write_cost

        # A key must live long enough to refill an empty bucket. Otherwise an
        # expired key would reset a user to a full burst too early.
        refill_seconds = math.ceil(burst / self.refill_per_second)
        self.key_ttl_seconds = max(key_ttl_seconds, refill_seconds + 60)
        self.socket_timeout = socket_timeout

        self._client: aioredis.Redis | None = None
        self._script: aioredis.client.Script | None = None
        self._script_lock = asyncio.Lock()

    async def _get_script(self) -> aioredis.client.Script:
        """Create the Redis client and register the Lua script lazily."""
        async with self._script_lock:
            if self._client is None:
                self._client = aioredis.Redis.from_url(
                    self.redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=self.socket_timeout,
                    socket_timeout=self.socket_timeout,
                )
            if self._script is None:
                self._script = self._client.register_script(_TOKEN_BUCKET_LUA)
            return self._script

    async def check(self, user_id: str, cost: int = 1) -> RateLimitDecision:
        """
        Consume ``cost`` tokens for ``user_id``.

        Raises:
            RateLimiterUnavailable: Redis could not answer the check.
        """
        if cost < 1:
            raise ValueError("cost must be at least 1")

        key = f"rl:{user_id}"
        try:
            script = await self._get_script()
            allowed, retry_after_ms, remaining = await script(
                keys=[key],
                args=[
                    self.burst,
                    self.refill_per_second,
                    cost,
                    self.key_ttl_seconds * 1000,
                ],
            )
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise RateLimiterUnavailable(str(exc)) from exc

        allowed_bool = bool(int(allowed))
        retry_seconds = 0
        if not allowed_bool:
            retry_seconds = max(1, math.ceil(int(retry_after_ms) / 1000))

        return RateLimitDecision(
            allowed=allowed_bool,
            remaining=int(remaining),
            retry_after_seconds=retry_seconds,
        )

    async def reset(self, user_id: str) -> None:
        """Delete a user's bucket. Used by tests and operational tooling."""
        await self._get_script()
        assert self._client is not None
        await self._client.delete(f"rl:{user_id}")

    async def close(self) -> None:
        """Close the underlying Redis connection pool."""
        client = self._client
        self._client = None
        self._script = None
        if client is None:
            return

        close_method = getattr(client, "aclose", None) or getattr(client, "close", None)
        if close_method is None:
            return
        result = close_method()
        if asyncio.iscoroutine(result):
            await result
