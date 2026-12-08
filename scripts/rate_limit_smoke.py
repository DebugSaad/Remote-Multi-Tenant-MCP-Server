"""
Rate-limit smoke test.

Exhausts a small token bucket, shows the 429-style retry decision, waits for the
refill, and proves the same user recovers. Run from the project root with Redis
available (docker compose up -d redis).
"""

import asyncio
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.mcp_server.config import settings
from src.mcp_server.rate_limit.limiter import RedisRateLimiter


def _safe_redis_target(url: str) -> str:
    """Describe Redis without exposing credentials."""
    parts = urlsplit(url)
    host = parts.hostname or "unknown"
    port = parts.port or 6379
    return f"{host}:{port}/{parts.path.lstrip('/') or '0'}"


async def main() -> int:
    limiter = RedisRateLimiter(
        settings.redis_url,
        burst=3,
        per_minute=120,
        write_cost=2,
        key_ttl_seconds=60,
    )
    user_id = f"smoke-{uuid.uuid4()}"
    print(f"Redis: {_safe_redis_target(settings.redis_url)}")
    print(f"Bucket: burst=3, refill=2 tokens/sec, key=rl:{user_id}")

    try:
        for attempt in range(1, 5):
            decision = await limiter.check(user_id)
            state = "ALLOWED" if decision.allowed else "BLOCKED"
            print(
                f"request {attempt}: {state}, remaining={decision.remaining}, "
                f"retry_after={decision.retry_after_seconds}s"
            )

        blocked = await limiter.check(user_id)
        if blocked.allowed:
            print("FAIL: expected the bucket to be exhausted")
            return 1

        wait_seconds = blocked.retry_after_seconds + 0.2
        print(f"waiting {wait_seconds:.1f}s for refill...")
        await asyncio.sleep(wait_seconds)

        recovered = await limiter.check(user_id)
        print(
            f"after refill: {'ALLOWED' if recovered.allowed else 'BLOCKED'}, "
            f"remaining={recovered.remaining}"
        )
        if not recovered.allowed:
            print("FAIL: bucket did not recover after waiting")
            return 1

        print("PASS: blocked and recovered")
        return 0
    finally:
        await limiter.reset(user_id)
        await limiter.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
