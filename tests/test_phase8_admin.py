"""
Phase 8 admin tests.

Coverage:
- dedicated app_admin grants and the audit SELECT policy;
- non-admin access is rejected before the admin service is called;
- admin user listing and system-wide activity;
- disabling a user revokes Redis sessions, calls Keycloak, and blocks the
  disabled user's next request immediately;
- the revoke endpoint revokes access without disabling the account;
- admin endpoints fail closed when Redis is unavailable.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import uuid

import pytest
import redis
from sqlalchemy import text
from starlette.testclient import TestClient

from src.mcp_server.admin.db import (
    close_admin_db,
    get_admin_transaction,
)
from src.mcp_server.admin.keycloak import KeycloakAdminError
from src.mcp_server.admin.service import AdminService
from src.mcp_server.auth.users import UserService
from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from src.mcp_server.sessions.store import RedisSessionStore, SessionStoreUnavailable
from src.mcp_server.shared.db import close_db, get_db_transaction
from tests.auth_helper import create_test_token, get_test_token_validator

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


class FakeKeycloak:
    """Records revocation calls instead of contacting Keycloak."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    async def revoke_user_sessions(self, external_id: str) -> bool:
        if self.fail:
            raise KeycloakAdminError("Keycloak unavailable")
        self.calls.append(external_id)
        return True


class ExplodingAdminService:
    """Proves that a non-admin request never reaches the admin pool."""

    async def close(self) -> None:
        return None

    async def list_users(self, **_kwargs):
        raise AssertionError("admin service must not be called for a non-admin")


class DownStore:
    def __init__(self) -> None:
        self.closed = False

    async def ping(self) -> None:
        raise SessionStoreUnavailable("redis down")

    async def close(self) -> None:
        self.closed = True


class ExplodingRepository:
    async def list_users(self, **_kwargs):
        raise AssertionError("admin repository must not be called while Redis is down")


def _admin_token(sub: str) -> str:
    return create_test_token(
        sub=sub,
        custom_claims={"realm_access": {"roles": ["admin"]}},
    )


def _user_token(sub: str) -> str:
    return create_test_token(sub=sub)


async def _seed_user_and_audit_async(
    sub: str,
    *,
    role: str = "user",
    tool_name: str = "ping",
    status: str = "success",
    duration_ms: int = 7,
) -> tuple[str, str]:
    """Create a user and one audit row, returning (external_id, internal_id)."""
    roles = ["admin"] if role == "admin" else []
    user = await UserService.get_or_create_user(
        {
            "sub": sub,
            "email": f"{sub}@example.com",
            "realm_access": {"roles": roles},
        }
    )
    async with get_db_transaction(user.id) as session:
        await session.execute(
            text("""
                INSERT INTO audit_log (user_id, tool_name, status, duration_ms)
                VALUES (:user_id, :tool, :status, :duration);
            """),
            {
                "user_id": user.id,
                "tool": tool_name,
                "status": status,
                "duration": duration_ms,
            },
        )
    return sub, user.id


def _seed_user_and_audit(
    sub: str,
    *,
    role: str = "user",
    tool_name: str = "ping",
    status: str = "success",
    duration_ms: int = 7,
) -> tuple[str, str]:
    """Run seeding and engine disposal in the same event loop."""

    async def seed_and_close() -> tuple[str, str]:
        try:
            return await _seed_user_and_audit_async(
                sub,
                role=role,
                tool_name=tool_name,
                status=status,
                duration_ms=duration_ms,
            )
        finally:
            await close_db()

    return asyncio.run(seed_and_close())


async def _seed_user_async(sub: str) -> str:
    user = await UserService.get_or_create_user(
        {"sub": sub, "email": f"{sub}@example.com"}
    )
    return user.id


def _seed_user(sub: str) -> str:
    """Create a user and dispose the engine in the same event loop."""

    async def seed_and_close() -> str:
        try:
            return await _seed_user_async(sub)
        finally:
            await close_db()

    return asyncio.run(seed_and_close())


def _create_session(session_id: str, user_id: str) -> None:
    async def create() -> None:
        store = RedisSessionStore(settings.redis_url, ttl_seconds=60, max_events=10)
        try:
            await store.create(session_id, user_id)
        finally:
            await store.close()

    asyncio.run(create())


def _redis_exists(key: str) -> bool:
    client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        return bool(client.exists(key))
    finally:
        client.close()


@contextmanager
def _client_for(
    token: str,
    *,
    admin_service: AdminService | ExplodingAdminService | None = None,
) -> Iterator[TestClient]:
    app = create_app(
        token_validator=get_test_token_validator(),
        admin_service=admin_service,
    )
    with TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


# ==============================================================================
# 1. Dedicated admin role and RLS policy
# ==============================================================================


def test_app_admin_reads_all_audit_rows_but_not_tenant_tables() -> None:
    """app_admin sees every audit row and still cannot touch notes or write audit."""
    if not settings.admin_database_url:
        pytest.skip("ADMIN_DATABASE_URL is not configured")

    async def run() -> None:
        sub_a = f"admin-grant-a-{uuid.uuid4().hex[:8]}"
        sub_b = f"admin-grant-b-{uuid.uuid4().hex[:8]}"
        _, user_a = await _seed_user_and_audit_async(sub_a, tool_name="list_notes")
        _, user_b = await _seed_user_and_audit_async(sub_b, tool_name="add_task")

        try:
            async with get_admin_transaction() as session:
                count = await session.scalar(
                    text("""
                        SELECT COUNT(*) FROM audit_log
                        WHERE user_id IN (:a, :b);
                    """),
                    {"a": user_a, "b": user_b},
                )
                assert int(count) == 2

            with pytest.raises(Exception) as notes_error:
                async with get_admin_transaction() as session:
                    await session.execute(text("SELECT * FROM notes LIMIT 1;"))
            assert "permission denied" in str(notes_error.value).lower()

            with pytest.raises(Exception) as insert_error:
                async with get_admin_transaction() as session:
                    await session.execute(
                        text("""
                            INSERT INTO audit_log (user_id, tool_name, status)
                            VALUES (:user_id, 'tampered', 'success');
                        """),
                        {"user_id": user_a},
                    )
            assert "permission denied" in str(insert_error.value).lower()
        finally:
            await close_admin_db()
            await close_db()

    asyncio.run(run())


def test_admin_can_update_only_is_active() -> None:
    """app_admin may flip is_active but cannot rewrite identity fields."""
    if not settings.admin_database_url:
        pytest.skip("ADMIN_DATABASE_URL is not configured")

    async def run() -> None:
        sub = f"admin-update-{uuid.uuid4().hex[:8]}"
        user_id = await _seed_user_async(sub)
        try:
            async with get_admin_transaction() as session:
                result = await session.execute(
                    text("UPDATE users SET is_active = false WHERE id = :id RETURNING id;"),
                    {"id": user_id},
                )
                assert result.first() is not None

            with pytest.raises(Exception) as role_error:
                async with get_admin_transaction() as session:
                    await session.execute(
                        text("UPDATE users SET role = 'admin' WHERE id = :id;"),
                        {"id": user_id},
                    )
            assert "permission denied" in str(role_error.value).lower()
        finally:
            await close_admin_db()
            await close_db()

    asyncio.run(run())


# ==============================================================================
# 2. Authorization before the admin pool
# ==============================================================================


def test_non_admin_gets_403_without_calling_admin_service() -> None:
    """A valid non-admin token receives a generic 403."""
    token = _user_token(f"non-admin-{uuid.uuid4().hex[:8]}")
    with _client_for(token, admin_service=ExplodingAdminService()) as client:
        response = client.get("/admin/users")
    assert response.status_code == 403
    assert response.json()["error"] == "forbidden"


def test_missing_token_gets_401_on_admin_endpoint() -> None:
    """Admin endpoints are behind the same Bearer middleware as /mcp."""
    app = create_app(token_validator=get_test_token_validator())
    with TestClient(app, base_url="http://testserver") as client:
        response = client.get("/admin/users")
    assert response.status_code == 401
    assert "www-authenticate" in {key.lower() for key in response.headers}


# ==============================================================================
# 3. Admin listing and usage
# ==============================================================================


def test_admin_lists_users_and_usage() -> None:
    """The admin pool joins users with audit rows for usage counts."""
    sub = f"listed-{uuid.uuid4().hex[:8]}"
    _, user_id = _seed_user_and_audit(sub, tool_name="ping", duration_ms=11)
    admin_sub = f"admin-list-{uuid.uuid4().hex[:8]}"

    with _client_for(_admin_token(admin_sub)) as client:
        listed = client.get("/admin/users", params={"search": sub})
        assert listed.status_code == 200
        payload = listed.json()
        assert payload["total"] == 1
        user = payload["users"][0]
        assert user["id"] == user_id
        assert user["external_id"] == sub
        assert user["total_calls"] >= 1

        activity = client.get(f"/admin/users/{user_id}/activity")
        assert activity.status_code == 200
        rows = activity.json()["activity"]
        assert rows[0]["tool_name"] == "ping"
        assert rows[0]["status"] == "success"
        assert rows[0]["duration_ms"] == 11

        system = client.get("/admin/audit", params={"user_id": user_id, "tool": "ping"})
        assert system.status_code == 200
        assert system.json()["total"] >= 1


def test_admin_cannot_disable_own_account() -> None:
    """Self-disable would lock out the last admin, so it is a conflict."""
    admin_sub = f"admin-self-{uuid.uuid4().hex[:8]}"
    service = AdminService(keycloak=FakeKeycloak())
    try:
        with _client_for(_admin_token(admin_sub), admin_service=service) as client:
            listed = client.get("/admin/users", params={"search": admin_sub})
            assert listed.status_code == 200
            admin_id = listed.json()["users"][0]["id"]

            response = client.post(f"/admin/users/{admin_id}/disable")
            assert response.status_code == 409
            assert response.json()["error"] == "conflict"
    finally:
        asyncio.run(service.close())


# ==============================================================================
# 4. Disable and revoke
# ==============================================================================


def test_disable_user_revokes_sessions_and_blocks_next_request() -> None:
    """Disabling flips is_active, deletes Redis sessions, and calls Keycloak."""
    target_sub = f"disable-target-{uuid.uuid4().hex[:8]}"
    target_id = _seed_user(target_sub)
    session_id = f"phase8-disable-{uuid.uuid4().hex}"
    _create_session(session_id, target_id)

    fake_keycloak = FakeKeycloak()
    service = AdminService(keycloak=fake_keycloak)
    admin_sub = f"admin-disable-{uuid.uuid4().hex[:8]}"

    try:
        with _client_for(_admin_token(admin_sub), admin_service=service) as client:
            response = client.post(f"/admin/users/{target_id}/disable")
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["disabled"] is True
            assert payload["tokens_revoked"] is True
            assert payload["sessions_revoked"] == 1
            assert payload["user"]["is_active"] is False
            assert fake_keycloak.calls == [target_sub]

        assert _redis_exists(f"session:{session_id}") is False

        with _client_for(_user_token(target_sub)) as client:
            denied = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "disabled-test", "version": "1.0"},
                    },
                },
                headers=MCP_HEADERS,
            )
        assert denied.status_code == 403
        assert denied.json()["error"] == "forbidden"
    finally:
        asyncio.run(service.close())


def test_revoke_user_keeps_account_active_but_deletes_sessions() -> None:
    """Revoke is a session/token cut-off, not an account disable."""
    target_sub = f"revoke-target-{uuid.uuid4().hex[:8]}"
    target_id = _seed_user(target_sub)
    session_id = f"phase8-revoke-{uuid.uuid4().hex}"
    _create_session(session_id, target_id)

    fake_keycloak = FakeKeycloak()
    service = AdminService(keycloak=fake_keycloak)
    admin_sub = f"admin-revoke-{uuid.uuid4().hex[:8]}"

    try:
        with _client_for(_admin_token(admin_sub), admin_service=service) as client:
            response = client.post(f"/admin/users/{target_id}/revoke")
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload["tokens_revoked"] is True
            assert payload["sessions_revoked"] == 1
            assert payload["user"]["is_active"] is True
            assert fake_keycloak.calls == [target_sub]

        assert _redis_exists(f"session:{session_id}") is False
    finally:
        asyncio.run(service.close())


def test_admin_endpoints_fail_closed_when_redis_is_down() -> None:
    """Admin access fails closed during a Redis outage."""
    service = AdminService(
        repository=ExplodingRepository(),
        session_store=DownStore(),  # type: ignore[arg-type]
        keycloak=FakeKeycloak(),
    )
    admin_sub = f"admin-down-{uuid.uuid4().hex[:8]}"
    with _client_for(_admin_token(admin_sub), admin_service=service) as client:
        response = client.get("/admin/users")
    assert response.status_code == 503
    assert response.json()["error"] == "admin_unavailable"


def test_disable_fails_closed_when_keycloak_revocation_fails() -> None:
    """A failed Keycloak logout leaves the account untouched."""
    target_sub = f"disable-keycloak-{uuid.uuid4().hex[:8]}"
    target_id = _seed_user(target_sub)
    service = AdminService(keycloak=FakeKeycloak(fail=True))
    admin_sub = f"admin-keycloak-{uuid.uuid4().hex[:8]}"

    try:
        with _client_for(_admin_token(admin_sub), admin_service=service) as client:
            response = client.post(f"/admin/users/{target_id}/disable")
            assert response.status_code == 503
            assert response.json()["error"] == "admin_unavailable"

            check = client.get(f"/admin/users/{target_id}")
            assert check.status_code == 200
            assert check.json()["user"]["is_active"] is True
    finally:
        asyncio.run(service.close())
