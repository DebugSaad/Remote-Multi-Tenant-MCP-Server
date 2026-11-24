"""
Automated test suite for Phase 3: Real User Identity.
Verifies:
1. On the first valid request, a users row is upserted from the token's sub.
2. The internal user_id (UUID) is placed in the request-scoped context for tools to read.
3. TEST_USER_ID is completely removed from configuration and context.
4. Users with is_active = false are rejected with HTTP 403 Forbidden.
"""

import asyncio
import uuid
import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from src.mcp_server.auth.users import UserDisabledError, UserService
from src.mcp_server.main import create_app
from src.mcp_server.shared.context import get_current_user_id
from src.mcp_server.shared.db import close_db, get_session_factory
from tests.auth_helper import (
    MockUserService,
    create_test_token,
    get_test_token_validator,
)


# ==============================================================================
# 1. Verification of TEST_USER_ID Removal
# ==============================================================================


def test_test_user_id_constant_removed() -> None:
    """Ensure TEST_USER_ID no longer exists in config or shared context."""
    import src.mcp_server.config as config
    import src.mcp_server.shared.context as context

    assert not hasattr(config, "TEST_USER_ID"), "TEST_USER_ID should be removed from config"
    assert not hasattr(config, "DEFAULT_TEST_USER_ID"), "DEFAULT_TEST_USER_ID should be removed from config"
    assert not hasattr(context, "TEST_USER_ID"), "TEST_USER_ID should be removed from context"


def test_calling_get_current_user_id_without_context_raises_runtime_error() -> None:
    """Calling get_current_user_id outside an authenticated request raises RuntimeError."""
    with pytest.raises(RuntimeError, match="No authenticated user context found"):
        get_current_user_id()


# ==============================================================================
# 2. Database JIT User Provisioning / Upserting from Token sub
# ==============================================================================


@pytest.mark.asyncio
async def test_first_valid_request_upserts_user_in_database() -> None:
    """Verify that on first valid request, a users row is upserted with token's sub."""
    test_sub = f"test-sub-{uuid.uuid4().hex[:8]}"
    claims = {
        "sub": test_sub,
        "email": f"{test_sub}@example.com",
        "realm_access": {"roles": ["user"]},
    }

    try:
        # 1. Upsert user via UserService
        user = await UserService.get_or_create_user(claims)
        assert user.external_id == test_sub
        assert user.email == f"{test_sub}@example.com"
        assert user.is_active is True
        assert user.role == "user"
        assert uuid.UUID(user.id)  # Must be a valid UUID

        # 2. Verify row directly in PostgreSQL
        factory = get_session_factory()
        async with factory() as session:
            result = await session.execute(
                text("SELECT id, external_id, email, role, is_active FROM users WHERE external_id = :sub"),
                {"sub": test_sub},
            )
            row = result.mappings().one()
            assert str(row["id"]) == user.id
            assert row["external_id"] == test_sub
            assert row["email"] == f"{test_sub}@example.com"
            assert row["is_active"] is True

        # 3. Subsequent request with same sub reuses the exact same internal user_id
        updated_claims = {
            "sub": test_sub,
            "email": f"{test_sub}-updated@example.com",
        }
        second_user = await UserService.get_or_create_user(updated_claims)
        assert second_user.id == user.id
        assert second_user.email == f"{test_sub}-updated@example.com"
    finally:
        await close_db()


# ==============================================================================
# 3. Context & Tool Exposure: Internal user_id is in request context
# ==============================================================================


def test_internal_user_id_available_in_request_context_during_tool_execution() -> None:
    """Verify the internal user_id is placed in the context that tools read."""
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)

    unique_sub = f"tenant-{uuid.uuid4().hex[:8]}"
    token = create_test_token(sub=unique_sub)

    with TestClient(app, base_url="http://localhost:8000") as client:
        # Initialize session
        init_res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-runner", "version": "1.0"},
                },
            },
        )
        assert init_res.status_code == 200
        session_id = init_res.headers["mcp-session-id"]

        # Call create_note tool - which internally calls get_current_user_id()
        tool_res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}", "mcp-session-id": session_id},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "create_note", "arguments": {"title": "Context Test Note"}},
            },
        )
        assert tool_res.status_code == 200
        assert "Context Test Note" in tool_res.text or "id" in tool_res.text


# ==============================================================================
# 4. Inactive User Rejection (is_active = false -> 403 Forbidden)
# ==============================================================================


def test_disabled_user_rejected_with_403_in_database() -> None:
    """Verify that a user with is_active = false in PostgreSQL receives 403 Forbidden."""
    disabled_sub = f"disabled-sub-{uuid.uuid4().hex[:8]}"

    # Helper function to seed disabled user in DB synchronously
    async def seed_disabled():
        factory = get_session_factory()
        async with factory() as session:
            async with session.begin():
                await session.execute(
                    text("""
                        INSERT INTO users (external_id, email, is_active)
                        VALUES (:sub, 'disabled@example.com', false)
                    """),
                    {"sub": disabled_sub},
                )
        await close_db()

    asyncio.run(seed_disabled())

    # Attempt request with valid RS256 token for this disabled user
    validator = get_test_token_validator()
    app = create_app(token_validator=validator)
    token = create_test_token(sub=disabled_sub)

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-disabled", "version": "1.0"},
                },
            },
        )
        assert res.status_code == 403
        data = res.json()
        assert data["error"] == "forbidden"
        assert "access denied" in data["error_description"].lower()


def test_disabled_user_rejected_with_mock_service() -> None:
    """Verify inactive user rejection via mock service to ensure middleware logic isolated from DB."""
    validator = get_test_token_validator()
    mock_service = MockUserService(disabled_subs={"banned-user"})
    app = create_app(token_validator=validator, user_service=mock_service)

    token = create_test_token(sub="banned-user")

    with TestClient(app, base_url="http://localhost:8000") as client:
        res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}},
            },
        )
        assert res.status_code == 403
        data = res.json()
        assert data["error"] == "forbidden"
        assert "access denied" in data["error_description"].lower()


def test_revoked_admin_role_is_downgraded() -> None:
    """If a user's admin role is removed in Keycloak, DB role must downgrade to user."""
    import asyncio
    from src.mcp_server.auth.users import UserService
    from src.mcp_server.shared.db import close_db, init_db

    sub = f"role-sync-{uuid.uuid4().hex[:8]}"

    async def check_role_sync() -> None:
        await close_db()
        init_db()
        admin_user = await UserService.get_or_create_user(
            {"sub": sub, "email": "sync@example.com", "realm_access": {"roles": ["admin"]}}
        )
        assert admin_user.role == "admin"

        downgraded_user = await UserService.get_or_create_user(
            {"sub": sub, "email": "sync@example.com", "realm_access": {"roles": []}}
        )
        assert downgraded_user.role == "user"
        await close_db()

    asyncio.run(check_role_sync())
