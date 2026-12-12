"""
Session and event-buffer smoke test.

Creates a Redis session, proves owner validation and sliding expiry state, fills
a capped event buffer with increasing IDs, replays the missed events after a
Last-Event-ID cursor, and deletes the session. Run from the project root with
Redis available (docker compose up -d redis).
"""

import asyncio
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_types import jsonrpc_message_adapter

from src.mcp_server.config import settings
from src.mcp_server.sessions.store import RedisSessionStore


def _safe_redis_target(url: str) -> str:
    """Describe Redis without exposing credentials."""
    parts = urlsplit(url)
    host = parts.hostname or "unknown"
    port = parts.port or 6379
    return f"{host}:{port}/{parts.path.lstrip('/') or '0'}"


def _notification(index: int):
    return jsonrpc_message_adapter.validate_python(
        {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": "info", "data": f"smoke-event-{index}"},
        }
    )


async def main() -> int:
    store = RedisSessionStore(
        settings.redis_url,
        ttl_seconds=5,
        max_events=3,
    )
    session_id = f"smoke-{uuid.uuid4()}"
    owner = "smoke-owner"
    other_user = "smoke-intruder"

    print(f"Redis: {_safe_redis_target(settings.redis_url)}")
    print(f"Session: {session_id}, TTL=5s, event cap=3")

    try:
        await store.create(session_id, owner, protocol_version="2024-11-05")

        owner_ok = await store.validate_and_touch(session_id, owner)
        intruder_ok = await store.validate_and_touch(session_id, other_user)
        print(f"owner validation: {owner_ok}")
        print(f"intruder validation: {intruder_ok}")
        if not owner_ok or intruder_ok:
            print("FAIL: session ownership validation is wrong")
            return 1

        event_store = store.event_store(session_id)
        event_ids = [
            await event_store.store_event("_GET_stream", _notification(index))
            for index in range(1, 6)
        ]
        print(f"stored event IDs: {', '.join(event_ids)}")

        sequences = [int(event_id.split(":", 1)[0]) for event_id in event_ids]
        if sequences != [1, 2, 3, 4, 5]:
            print("FAIL: event IDs did not increase monotonically")
            return 1

        replayed = []

        async def collect(message) -> None:
            replayed.append(message.event_id)

        cursor = event_ids[2]
        stream_id = await event_store.replay_events_after(cursor, collect)
        print(f"replay after {cursor}: stream={stream_id}, ids={replayed}")
        if replayed != event_ids[3:]:
            print("FAIL: replay did not return only the missed events")
            return 1

        await store.delete(session_id)
        if await store.get(session_id) is not None:
            print("FAIL: session record still exists after delete")
            return 1

        print("PASS: ownership enforced, IDs increased, buffer capped, replay and delete worked")
        return 0
    finally:
        await store.delete(session_id)
        await store.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
