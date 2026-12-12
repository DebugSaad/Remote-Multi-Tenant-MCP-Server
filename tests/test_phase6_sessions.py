"""
Phase 6 session and streaming tests.

The HTTP tests exercise the Redis-backed session manager through the real
application. Event-buffer tests use the Redis store directly so cap, ordering,
and replay behavior are deterministic without holding an SSE connection open.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import redis
from redis import asyncio as aioredis
from starlette.testclient import TestClient

from mcp_types import jsonrpc_message_adapter

from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from src.mcp_server.sessions.store import RedisSessionStore
from tests.auth_helper import MockUserService, create_test_token, get_test_token_validator

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _user_id(sub: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, sub))


def _session_keys(session_id: str) -> tuple[str, str, str]:
    return (
        f"session:{session_id}",
        f"events:{session_id}",
        f"events:{session_id}:seq",
    )


def _initialize_body(protocol_version: str = "2024-11-05") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "phase6-test", "version": "1.0"},
        },
    }


def _tools_list_body(request_id: int = 2) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/list",
        "params": {},
    }


def _notification(index: int) -> object:
    return jsonrpc_message_adapter.validate_python(
        {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": "info", "data": f"event-{index}"},
        }
    )


def _sync_redis() -> redis.Redis:
    return redis.Redis.from_url(settings.redis_url, decode_responses=True)


@contextmanager
def _app_client(
    *,
    sub: str,
    store: RedisSessionStore | None = None,
) -> Iterator[tuple[TestClient, str]]:
    """Yield a TestClient and its token for one deterministic user."""
    token = create_test_token(sub=sub)
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        session_store=store,
    )
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client, token


def _init_session(client: TestClient, *, protocol_version: str = "2024-11-05") -> str:
    response = client.post("/mcp", json=_initialize_body(protocol_version), headers=MCP_HEADERS)
    assert response.status_code == 200
    session_id = response.headers["mcp-session-id"]
    assert session_id

    ack = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"mcp-session-id": session_id, **MCP_HEADERS},
    )
    assert ack.status_code in (200, 202)
    return session_id


def test_initialize_creates_redis_session_metadata() -> None:
    """initialize must create session:{id} with the owner, last_seen, and TTL."""
    sub = f"phase6-meta-{uuid.uuid4()}"
    store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=10)
    raw = _sync_redis()
    session_id: str | None = None
    try:
        with _app_client(sub=sub, store=store) as (client, _token):
            session_id = _init_session(client)

            session_key, _events_key, _sequence_key = _session_keys(session_id)
            metadata = raw.hgetall(session_key)
            assert metadata["user_id"] == _user_id(sub)
            assert metadata["last_seen"]
            assert metadata["created_at"]
            assert metadata["protocol_version"] == "2024-11-05"
            stored_params = json.loads(metadata["client_params"])
            assert stored_params["clientInfo"]["name"] == "phase6-test"

            ttl = raw.ttl(session_key)
            assert 0 < ttl <= 60
    finally:
        if session_id:
            raw.delete(*_session_keys(session_id))
        raw.close()


def test_wrong_user_cannot_use_another_users_session() -> None:
    """A session ID alone grants nothing; the token user must own the session."""
    sub_a = f"phase6-owner-{uuid.uuid4()}"
    sub_b = f"phase6-other-{uuid.uuid4()}"
    raw = _sync_redis()
    session_id: str | None = None
    try:
        with _app_client(sub=sub_a) as (client, _token_a):
            session_id = _init_session(client)

            intruder_token = create_test_token(sub=sub_b)
            intrusion = client.post(
                "/mcp",
                json=_tools_list_body(),
                headers={
                    "Authorization": f"Bearer {intruder_token}",
                    "mcp-session-id": session_id,
                    **MCP_HEADERS,
                },
            )
            assert intrusion.status_code == 404
            assert "session" in intrusion.text.lower()

            # The owner's session must remain usable after the rejected attempt.
            owner_request = client.post(
                "/mcp",
                json=_tools_list_body(3),
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert owner_request.status_code == 200
            assert "tools" in owner_request.text

            session_key, _events_key, _sequence_key = _session_keys(session_id)
            assert raw.hget(session_key, "user_id") == _user_id(sub_a)
    finally:
        if session_id:
            raw.delete(*_session_keys(session_id))
        raw.close()


def test_session_ttl_slides_and_expired_session_is_rejected() -> None:
    """Each request refreshes the sliding TTL; after expiry the session is gone."""
    sub = f"phase6-ttl-{uuid.uuid4()}"
    store = RedisSessionStore(settings.redis_url, ttl_seconds=4, max_events=10)
    raw = _sync_redis()
    session_id: str | None = None
    try:
        with _app_client(sub=sub, store=store) as (client, _token):
            session_id = _init_session(client)
            session_key, _events_key, _sequence_key = _session_keys(session_id)
            assert raw.ttl(session_key) <= 4

            time.sleep(2.1)
            before_touch = raw.ttl(session_key)
            assert before_touch <= 2

            touched = client.post(
                "/mcp",
                json=_tools_list_body(10),
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert touched.status_code == 200
            after_touch = raw.ttl(session_key)
            assert after_touch > before_touch
            assert after_touch >= 3

            time.sleep(4.2)
            expired = client.post(
                "/mcp",
                json=_tools_list_body(11),
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert expired.status_code == 404
            assert raw.exists(session_key) == 0
    finally:
        if session_id:
            raw.delete(*_session_keys(session_id))
        raw.close()


def test_delete_closes_session_and_removes_events() -> None:
    """DELETE must remove the session record and its event buffer and counter."""
    sub = f"phase6-delete-{uuid.uuid4()}"
    raw = _sync_redis()
    session_id: str | None = None
    try:
        with _app_client(sub=sub) as (client, _token):
            session_id = _init_session(client)
            session_key, events_key, sequence_key = _session_keys(session_id)

            raw.zadd(events_key, {"buffered-event": 1})
            raw.set(sequence_key, "1")

            deleted = client.delete(
                "/mcp",
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert deleted.status_code == 200
            assert raw.exists(session_key, events_key, sequence_key) == 0

            after = client.post(
                "/mcp",
                json=_tools_list_body(),
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert after.status_code == 404
    finally:
        if session_id:
            raw.delete(*_session_keys(session_id))
        raw.close()


async def test_event_buffer_is_capped_and_ids_increase() -> None:
    """Buffered events keep increasing IDs and the oldest events are dropped."""
    store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=3)
    session_id = f"phase6-events-{uuid.uuid4()}"
    raw = aioredis.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        event_store = store.event_store(session_id)
        event_ids = [
            await event_store.store_event("_GET_stream", _notification(index))
            for index in range(5)
        ]

        sequences = [int(event_id.split(":", 1)[0]) for event_id in event_ids]
        assert sequences == [1, 2, 3, 4, 5]
        assert all(event_id.endswith(":_GET_stream") for event_id in event_ids)

        events_key = f"events:{session_id}"
        assert await raw.zcard(events_key) == 3
        assert await raw.ttl(events_key) > 0

        remaining = await raw.zrange(events_key, 0, -1)
        payloads = [json.loads(member) for member in remaining]
        assert [payload["i"] for payload in payloads] == event_ids[-3:]
    finally:
        await store.delete(session_id)
        await raw.aclose()
        await store.close()


async def test_replay_returns_missed_events_without_receiving_priming_events() -> None:
    """Replay after Last-Event-ID returns later events on the same stream only."""
    store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=10)
    session_id = f"phase6-replay-{uuid.uuid4()}"
    try:
        event_store = store.event_store(session_id)
        priming_id = await event_store.store_event("_GET_stream", None)
        first_id = await event_store.store_event("_GET_stream", _notification(1))
        second_id = await event_store.store_event("_GET_stream", _notification(2))
        other_stream_id = await event_store.store_event("7", _notification(9))

        replayed = []

        async def collect(message) -> None:
            replayed.append(message)

        stream_id = await event_store.replay_events_after(priming_id, collect)
        assert stream_id == "_GET_stream"
        assert [message.event_id for message in replayed] == [first_id, second_id]
        assert [message.message.params["data"] for message in replayed] == [
            "event-1",
            "event-2",
        ]
        assert other_stream_id not in {message.event_id for message in replayed}

        # A cursor that is no longer buffered cannot be resumed.
        assert await event_store.replay_events_after("9999:_GET_stream", collect) is None
    finally:
        await store.delete(session_id)
        await store.close()


def test_http_last_event_id_replays_buffered_events() -> None:
    """A GET with Last-Event-ID receives the missed event from the Redis buffer."""
    sub = f"phase6-http-replay-{uuid.uuid4()}"
    raw = _sync_redis()
    session_id: str | None = None
    try:
        with _app_client(sub=sub) as (client, _token):
            session_id = _init_session(client)

            async def append_events() -> tuple[str, str]:
                prep_store = RedisSessionStore(
                    settings.redis_url,
                    ttl_seconds=60,
                    max_events=10,
                )
                try:
                    event_store = prep_store.event_store(session_id)
                    priming_id = await event_store.store_event("_GET_stream", None)
                    message_id = await event_store.store_event(
                        "_GET_stream",
                        _notification(42),
                    )
                    return priming_id, message_id
                finally:
                    await prep_store.close()

            priming_id, message_id = asyncio.run(append_events())

            lines: list[str] = []
            with client.stream(
                "GET",
                "/mcp",
                headers={
                    "mcp-session-id": session_id,
                    "Last-Event-ID": priming_id,
                    "Accept": "text/event-stream",
                },
            ) as response:
                assert response.status_code == 200
                assert "text/event-stream" in response.headers["content-type"]
                for line in response.iter_lines():
                    if line:
                        lines.append(line)
                    if any("event-42" in item for item in lines):
                        break

            assert f"id: {message_id}" in lines
            data_line = next(item for item in lines if item.startswith("data: "))
            payload = json.loads(data_line[len("data: ") :])
            assert payload["params"]["data"] == "event-42"
    finally:
        if session_id:
            raw.delete(*_session_keys(session_id))
        raw.close()


def test_session_is_adopted_by_a_second_app_instance() -> None:
    """A valid Redis session is served by another app copy without local state."""
    sub = f"phase6-adopt-{uuid.uuid4()}"
    validator = get_test_token_validator()
    token = create_test_token(sub=sub)
    headers = {"Authorization": f"Bearer {token}"}
    raw = _sync_redis()
    session_id: str | None = None

    app_one = create_app(token_validator=validator, user_service=MockUserService())
    app_two = create_app(token_validator=validator, user_service=MockUserService())
    try:
        with TestClient(app_one, base_url="http://testserver", headers=headers) as first:
            session_id = _init_session(first)

        # The first app is shut down; only Redis remains.
        with TestClient(app_two, base_url="http://testserver", headers=headers) as second:
            adopted = second.post(
                "/mcp",
                json=_tools_list_body(20),
                headers={"mcp-session-id": session_id, **MCP_HEADERS},
            )
            assert adopted.status_code == 200
            assert "tools" in adopted.text

            intruder = create_test_token(sub=f"phase6-intruder-{uuid.uuid4()}")
            rejected = second.post(
                "/mcp",
                json=_tools_list_body(21),
                headers={
                    "Authorization": f"Bearer {intruder}",
                    "mcp-session-id": session_id,
                    **MCP_HEADERS,
                },
            )
            assert rejected.status_code == 404
    finally:
        if session_id:
            raw.delete(*_session_keys(session_id))
        raw.close()


def test_session_store_outage_fails_closed() -> None:
    """A Redis outage must reject initialize instead of creating an untracked session."""
    sub = f"phase6-outage-{uuid.uuid4()}"
    store = RedisSessionStore(
        "redis://127.0.0.1:6390/0",
        ttl_seconds=60,
        max_events=10,
        socket_timeout=0.2,
    )
    with _app_client(sub=sub, store=store) as (client, _token):
        response = client.post("/mcp", json=_initialize_body(), headers=MCP_HEADERS)

        assert response.status_code == 503
        assert "mcp-session-id" not in response.headers
        body = response.json()
        assert body["error"]["message"] == "Session store unavailable"
