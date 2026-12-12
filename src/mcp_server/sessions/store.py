"""
Redis session and resumable-event storage.

Session metadata lives at ``session:{session_id}`` as a hash with the owner,
timestamps, and the initialize state needed to adopt a session in another app
instance. Stream events live in the capped sorted set
``events:{session_id}``. Event IDs are session-local increasing integers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.streamable_http import EventMessage, EventStore, StreamId
from mcp_types import jsonrpc_message_adapter
from redis import asyncio as aioredis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


class SessionStoreUnavailable(RuntimeError):
    """Raised when Redis cannot answer a session or event-store operation."""


def _session_key(session_id: str) -> str:
    return f"session:{session_id}"


def _events_key(session_id: str) -> str:
    return f"events:{session_id}"


def _sequence_key(session_id: str) -> str:
    return f"events:{session_id}:seq"


# KEYS: session, events, sequence
# ARGV: expected user_id, TTL seconds, current unix time
# Returns 0 for missing, -1 for a different owner, 1 for valid.
_TOUCH_SESSION_LUA = """
local key = KEYS[1]
local events_key = KEYS[2]
local sequence_key = KEYS[3]
local expected_user = ARGV[1]
local ttl = tonumber(ARGV[2])
local now = ARGV[3]

local owner = redis.call("HGET", key, "user_id")
if not owner then
    return 0
end
if owner ~= expected_user then
    return -1
end

redis.call("HSET", key, "last_seen", now)
redis.call("EXPIRE", key, ttl)
redis.call("EXPIRE", events_key, ttl)
redis.call("EXPIRE", sequence_key, ttl)
return 1
"""


class RedisSessionStore:
    """Session ownership, sliding expiry, and event storage in Redis."""

    def __init__(
        self,
        redis_url: str,
        *,
        ttl_seconds: int = 1800,
        max_events: int = 1000,
        socket_timeout: float = 1.0,
    ) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be at least 1")
        if max_events < 1:
            raise ValueError("max_events must be at least 1")

        self.redis_url = redis_url
        self.ttl_seconds = ttl_seconds
        self.max_events = max_events
        self.socket_timeout = socket_timeout

        self._client: aioredis.Redis | None = None
        self._touch_script: aioredis.client.Script | None = None
        self._lock = asyncio.Lock()

    async def _get_client(self) -> aioredis.Redis:
        async with self._lock:
            if self._client is None:
                self._client = aioredis.Redis.from_url(
                    self.redis_url,
                    encoding="utf-8",
                    decode_responses=True,
                    socket_connect_timeout=self.socket_timeout,
                    socket_timeout=self.socket_timeout,
                )
                self._touch_script = self._client.register_script(_TOUCH_SESSION_LUA)
            return self._client

    async def create(
        self,
        session_id: str,
        user_id: str,
        *,
        protocol_version: str | None = None,
        client_params: dict[str, Any] | None = None,
    ) -> None:
        """Create session metadata with the configured sliding TTL."""
        now = str(int(time.time()))
        metadata: dict[str, str] = {
            "user_id": str(user_id),
            "created_at": now,
            "last_seen": now,
        }
        if protocol_version:
            metadata["protocol_version"] = protocol_version
        if client_params is not None:
            metadata["client_params"] = json.dumps(
                client_params,
                separators=(",", ":"),
                ensure_ascii=False,
            )

        key = _session_key(session_id)
        try:
            client = await self._get_client()
            pipe = client.pipeline(transaction=True)
            pipe.hset(key, mapping=metadata)
            pipe.expire(key, self.ttl_seconds)
            await pipe.execute()
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc

    async def validate_and_touch(self, session_id: str, user_id: str) -> bool:
        """Return True only for a live session owned by ``user_id``; refresh TTL."""
        try:
            client = await self._get_client()
            assert self._touch_script is not None
            result = await self._touch_script(
                client=client,
                keys=[
                    _session_key(session_id),
                    _events_key(session_id),
                    _sequence_key(session_id),
                ],
                args=[str(user_id), self.ttl_seconds, str(int(time.time()))],
            )
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc
        return int(result) == 1

    async def get(self, session_id: str) -> dict[str, str] | None:
        """Return session metadata without changing its TTL."""
        try:
            client = await self._get_client()
            data = await client.hgetall(_session_key(session_id))
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc
        return data or None

    async def delete(self, session_id: str) -> None:
        """Delete the session, its event buffer, and its event counter."""
        try:
            client = await self._get_client()
            await client.delete(
                _session_key(session_id),
                _events_key(session_id),
                _sequence_key(session_id),
            )
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc

    async def ttl(self, session_id: str) -> int:
        """Return the remaining session TTL in seconds, or -2 when missing."""
        try:
            client = await self._get_client()
            return int(await client.ttl(_session_key(session_id)))
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc

    async def ping(self) -> None:
        """Raise ``SessionStoreUnavailable`` when Redis cannot answer."""
        try:
            client = await self._get_client()
            await client.ping()
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc

    async def delete_all_for_user(self, user_id: str) -> int:
        """
        Delete every Redis session owned by ``user_id``.

        Admin revocation is rare, so a bounded SCAN is preferable to adding a
        second index that could drift from the authoritative session hashes.
        """
        deleted = 0
        try:
            client = await self._get_client()
            cursor = 0
            while True:
                cursor, keys = await client.scan(
                    cursor=cursor,
                    match="session:*",
                    count=100,
                )
                for key in keys:
                    owner = await client.hget(key, "user_id")
                    if owner != str(user_id):
                        continue
                    session_id = key.split(":", 1)[1]
                    await client.delete(
                        _session_key(session_id),
                        _events_key(session_id),
                        _sequence_key(session_id),
                    )
                    deleted += 1
                if int(cursor) == 0:
                    break
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc
        return deleted

    def event_store(self, session_id: str) -> "RedisEventStore":
        """Return an event store bound to one session's Redis keys."""
        return RedisEventStore(self, session_id)

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._touch_script = None
        if client is None:
            return

        close_method = getattr(client, "aclose", None) or getattr(client, "close", None)
        if close_method is None:
            return
        result = close_method()
        if asyncio.iscoroutine(result):
            await result


class RedisEventStore(EventStore):
    """Capped, Redis-backed event buffer for one MCP session."""

    def __init__(self, store: RedisSessionStore, session_id: str) -> None:
        self._store = store
        self.session_id = session_id

    async def store_event(self, stream_id: StreamId, message: Any) -> str:
        """Append an event and return its increasing session-local event ID."""
        events_key = _events_key(self.session_id)
        sequence_key = _sequence_key(self.session_id)

        try:
            client = await self._store._get_client()
            sequence = int(await client.incr(sequence_key))
            event_id = f"{sequence}:{stream_id}"
            payload = {
                "i": event_id,
                "s": stream_id,
                "m": (
                    None
                    if message is None
                    else message.model_dump(mode="json", by_alias=True, exclude_unset=True)
                ),
            }
            member = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)

            pipe = client.pipeline(transaction=True)
            pipe.zadd(events_key, {member: sequence})
            pipe.zremrangebyrank(
                events_key,
                0,
                -(self._store.max_events + 1),
            )
            pipe.expire(events_key, self._store.ttl_seconds)
            pipe.expire(sequence_key, self._store.ttl_seconds)
            await pipe.execute()
            return event_id
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc

    async def replay_events_after(
        self,
        last_event_id: str,
        send_callback: Callable[[EventMessage], Awaitable[None]],
    ) -> StreamId | None:
        """
        Replay events from the same stream after ``last_event_id``.

        Returns the stream ID when the cursor is still buffered, otherwise None.
        Priming events (stored with no message) advance the cursor but are not
        emitted to the client.
        """
        sequence_text, separator, _ = last_event_id.partition(":")
        if not separator or not sequence_text.isdigit():
            return None
        sequence = int(sequence_text)

        events_key = _events_key(self.session_id)
        try:
            client = await self._store._get_client()

            cursor_rows = await client.zrangebyscore(events_key, sequence, sequence)
            cursor_stream: str | None = None
            for member in cursor_rows:
                payload = json.loads(member)
                if payload.get("i") == last_event_id:
                    cursor_stream = payload.get("s")
                    break
            if cursor_stream is None:
                return None

            rows = await client.zrangebyscore(events_key, f"({sequence}", "+inf")
            for member in rows:
                payload = json.loads(member)
                if payload.get("s") != cursor_stream:
                    continue

                message_data = payload.get("m")
                if message_data is None:
                    continue

                message = jsonrpc_message_adapter.validate_python(
                    message_data,
                    by_name=False,
                )
                await send_callback(
                    EventMessage(message=message, event_id=payload["i"])
                )
            return cursor_stream
        except (RedisError, OSError, asyncio.TimeoutError) as exc:
            raise SessionStoreUnavailable(str(exc)) from exc
