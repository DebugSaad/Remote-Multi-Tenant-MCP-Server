"""
Phase 9 admin unit and edge-case tests.

Coverage:
- Keycloak Admin API client: token acquisition, user lookup, logout, and
  fail-closed error handling using a mocked HTTP transport;
- AdminService fail-closed dependency handling and not-found/conflict paths;
- admin route validation, error mapping, and missing-service handling;
- admin repository pagination/search escaping and admin DB lifecycle.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from src.mcp_server.admin import keycloak as keycloak_module
from src.mcp_server.admin.db import (
    AdminDatabaseUnavailable,
    admin_ping,
    close_admin_db,
    get_admin_session_factory,
    get_admin_transaction,
    init_admin_db,
)
from src.mcp_server.admin.keycloak import KeycloakAdminClient, KeycloakAdminError
from src.mcp_server.admin.repository import AdminRepository
from src.mcp_server.admin.routes import _admin_denied, _actor_id
from src.mcp_server.admin.service import (
    AdminConflict,
    AdminDependencyUnavailable,
    AdminNotFound,
    AdminService,
)
from src.mcp_server.auth.users import UserService
from src.mcp_server.config import settings
from src.mcp_server.main import create_app
from src.mcp_server.shared.context import reset_current_user, set_current_user
from src.mcp_server.shared.db import close_db
from src.mcp_server.sessions.store import SessionStoreUnavailable
from tests.auth_helper import (
    MockUserService,
    create_test_token,
    get_test_token_validator,
)

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


# ==============================================================================
# 1. Keycloak Admin API client
# ==============================================================================


def _patch_keycloak_transport(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(keycloak_module.httpx, "AsyncClient", factory)


def test_keycloak_urls_and_timeout_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admin URL/token URL derivation supports explicit and issuer-based config."""
    monkeypatch.setattr(settings, "keycloak_admin_url", None)
    monkeypatch.setattr(settings, "auth_issuer_url", "http://kc.local:8080/realms/mcp")
    monkeypatch.setattr(settings, "keycloak_admin_realm", "master")
    assert keycloak_module._admin_base_url() == "http://kc.local:8080/admin/realms/mcp"
    assert (
        keycloak_module._token_url()
        == "http://kc.local:8080/realms/master/protocol/openid-connect/token"
    )

    monkeypatch.setattr(
        settings,
        "keycloak_admin_url",
        "http://kc.local:8080/admin/realms/custom/",
    )
    assert keycloak_module._admin_base_url() == "http://kc.local:8080/admin/realms/custom"

    custom = KeycloakAdminClient(timeout=2.5)
    assert custom.timeout == 2.5
    assert KeycloakAdminClient().timeout == settings.admin_request_timeout_seconds


@pytest.mark.asyncio
async def test_keycloak_requires_admin_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing admin password fails closed before any HTTP call."""
    monkeypatch.setattr(settings, "keycloak_admin_password", None)
    client = KeycloakAdminClient()
    assert client.configured is False
    with pytest.raises(KeycloakAdminError, match="not configured"):
        await client.revoke_user_sessions("kc-user")


@pytest.mark.asyncio
async def test_keycloak_revokes_sessions_for_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Happy path: admin token, UUID lookup, and logout."""
    monkeypatch.setattr(settings, "keycloak_admin_password", "test-secret")
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        if request.method == "GET" and "/users/" in request.url.path:
            return httpx.Response(200, json={"id": "kc-user"})
        if request.method == "POST" and request.url.path.endswith("/users/kc-user/logout"):
            assert request.headers["Authorization"] == "Bearer admin-token"
            return httpx.Response(204)
        raise AssertionError(f"Unexpected Keycloak request: {request.method} {request.url}")

    _patch_keycloak_transport(monkeypatch, handler)
    result = await KeycloakAdminClient(timeout=1.0).revoke_user_sessions("kc-user")
    assert result is True
    assert any(method == "POST" and path.endswith("/token") for method, path in calls)


@pytest.mark.asyncio
async def test_keycloak_lookup_falls_back_to_username_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-UUID subject falls back from GET /users/{id} to exact username search."""
    monkeypatch.setattr(settings, "keycloak_admin_password", "test-secret")
    searched: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        if request.method == "GET" and "/users/" in request.url.path:
            return httpx.Response(404)
        if request.method == "GET" and request.url.path.endswith("/users"):
            searched.update(dict(request.url.params))
            return httpx.Response(200, json=[{"id": "found-id"}])
        if request.method == "POST" and request.url.path.endswith("/users/found-id/logout"):
            return httpx.Response(200)
        raise AssertionError(f"Unexpected Keycloak request: {request.method} {request.url}")

    _patch_keycloak_transport(monkeypatch, handler)
    result = await KeycloakAdminClient().revoke_user_sessions("ali user")
    assert result is True
    assert searched == {"username": "ali user", "exact": "true"}


@pytest.mark.asyncio
async def test_keycloak_returns_false_when_user_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown users have no sessions to revoke and return False."""
    monkeypatch.setattr(settings, "keycloak_admin_password", "test-secret")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        if request.method == "GET" and "/users/" in request.url.path:
            return httpx.Response(400)
        if request.method == "GET" and request.url.path.endswith("/users"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"Unexpected Keycloak request: {request.method} {request.url}")

    _patch_keycloak_transport(monkeypatch, handler)
    assert await KeycloakAdminClient().revoke_user_sessions("missing") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_response", "expected"),
    [
        (httpx.Response(401, text="denied"), "token request failed with 401"),
        (httpx.Response(200, json={}), "did not include a token"),
    ],
)
async def test_keycloak_admin_token_errors(
    monkeypatch: pytest.MonkeyPatch,
    token_response: httpx.Response,
    expected: str,
) -> None:
    """Admin token failures raise KeycloakAdminError with a useful message."""
    monkeypatch.setattr(settings, "keycloak_admin_password", "test-secret")
    _patch_keycloak_transport(monkeypatch, lambda _request: token_response)
    with pytest.raises(KeycloakAdminError, match=expected):
        await KeycloakAdminClient().revoke_user_sessions("kc-user")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("get_responses", "logout_status", "expected"),
    [
        ([httpx.Response(500)], 200, "user lookup failed with 500"),
        ([httpx.Response(404), httpx.Response(500)], 200, "user search failed with 500"),
        ([httpx.Response(200, json={})], 200, "no logout expected"),
        ([httpx.Response(404), httpx.Response(200, json={"not": "a list"})], 200, "no logout expected"),
        ([httpx.Response(200, json={"id": "kc-user"})], 500, "logout failed with 500"),
    ],
)
async def test_keycloak_error_and_empty_lookup_paths(
    monkeypatch: pytest.MonkeyPatch,
    get_responses: list[httpx.Response],
    logout_status: int,
    expected: str,
) -> None:
    """Lookup/logout failures raise; missing IDs return False."""
    monkeypatch.setattr(settings, "keycloak_admin_password", "test-secret")
    gets = iter(get_responses)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "admin-token"})
        if request.method == "GET":
            return next(gets)
        if request.method == "POST" and request.url.path.endswith("/logout"):
            return httpx.Response(logout_status)
        raise AssertionError(f"Unexpected Keycloak request: {request.method} {request.url}")

    _patch_keycloak_transport(monkeypatch, handler)
    client = KeycloakAdminClient()
    if expected == "no logout expected":
        assert await client.revoke_user_sessions("kc-user") is False
    else:
        with pytest.raises(KeycloakAdminError, match=expected):
            await client.revoke_user_sessions("kc-user")


# ==============================================================================
# 2. AdminService unit paths
# ==============================================================================


class _FakeStore:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.closed = False
        self.deleted_for: list[str] = []

    async def ping(self) -> None:
        if self.fail:
            raise SessionStoreUnavailable("redis down")

    async def delete_all_for_user(self, user_id: str) -> int:
        if self.fail:
            raise SessionStoreUnavailable("redis down")
        self.deleted_for.append(user_id)
        return 3

    async def close(self) -> None:
        self.closed = True


class _FakeKeycloak:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    async def revoke_user_sessions(self, external_id: str) -> bool:
        if self.fail:
            raise KeycloakAdminError("keycloak down")
        self.calls.append(external_id)
        return True


class _FakeRepository:
    def __init__(self, user: dict[str, Any] | None = None) -> None:
        self.user = user or {
            "id": "11111111-1111-1111-1111-111111111111",
            "external_id": "kc-user",
            "email": "user@example.com",
            "role": "user",
            "is_active": True,
            "created_at": None,
            "total_calls": 1,
            "last_activity": None,
        }
        self.update_result = True
        self.raise_db_error = False

    async def _maybe_fail(self) -> None:
        if self.raise_db_error:
            raise AdminDatabaseUnavailable("admin db down")

    async def list_users(self, **_kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        await self._maybe_fail()
        return [self.user], 1

    async def get_user(self, _user_id: str) -> dict[str, Any] | None:
        await self._maybe_fail()
        return self.user

    async def list_activity(self, **_kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        await self._maybe_fail()
        return [{"id": "row"}], 1

    async def set_active(self, _user_id: str, is_active: bool) -> bool:
        await self._maybe_fail()
        if self.update_result:
            self.user["is_active"] = is_active
        return self.update_result


@pytest.mark.asyncio
async def test_admin_service_dependency_and_repository_errors() -> None:
    """Redis, Keycloak, and admin DB failures all map to AdminDependencyUnavailable."""
    repo = _FakeRepository()
    store = _FakeStore(fail=True)
    service = AdminService(
        repository=repo,
        session_store=store,  # type: ignore[arg-type]
        keycloak=_FakeKeycloak(),
    )
    with pytest.raises(AdminDependencyUnavailable):
        await service.list_users()
    with pytest.raises(AdminDependencyUnavailable):
        await service.get_user(repo.user["id"])
    with pytest.raises(AdminDependencyUnavailable):
        await service.get_user_activity(repo.user["id"])
    with pytest.raises(AdminDependencyUnavailable):
        await service.list_activity()
    with pytest.raises(AdminDependencyUnavailable):
        await service.disable_user(repo.user["id"], actor_id="actor")
    with pytest.raises(AdminDependencyUnavailable):
        await service.enable_user(repo.user["id"], actor_id="actor")
    with pytest.raises(AdminDependencyUnavailable):
        await service.revoke_user(repo.user["id"], actor_id="actor")
    assert store.closed is False
    await service.close()
    assert store.closed is False

    healthy_store = _FakeStore()
    service = AdminService(
        repository=repo,
        session_store=healthy_store,  # type: ignore[arg-type]
        keycloak=_FakeKeycloak(),
    )
    repo.raise_db_error = True
    with pytest.raises(AdminDependencyUnavailable):
        await service.list_users()
    with pytest.raises(AdminDependencyUnavailable):
        await service.get_user(repo.user["id"])
    with pytest.raises(AdminDependencyUnavailable):
        await service.get_user_activity(repo.user["id"])
    with pytest.raises(AdminDependencyUnavailable):
        await service.list_activity()
    with pytest.raises(AdminDependencyUnavailable):
        await service.disable_user(repo.user["id"], actor_id="actor")
    with pytest.raises(AdminDependencyUnavailable):
        await service.enable_user(repo.user["id"], actor_id="actor")

    repo.raise_db_error = False
    repo.user["id"] = "22222222-2222-2222-2222-222222222222"
    revoke_service = AdminService(
        repository=repo,
        session_store=healthy_store,  # type: ignore[arg-type]
        keycloak=_FakeKeycloak(fail=True),
    )
    with pytest.raises(AdminDependencyUnavailable):
        await revoke_service.revoke_user(repo.user["id"], actor_id="actor")

    store.fail = False
    failing_store = _FakeStore()
    failing_keycloak = _FakeKeycloak()
    service = AdminService(
        repository=repo,
        session_store=failing_store,  # type: ignore[arg-type]
        keycloak=failing_keycloak,
    )

    async def fail_delete(_user_id: str) -> int:
        raise SessionStoreUnavailable("redis down")

    failing_store.delete_all_for_user = fail_delete  # type: ignore[method-assign]
    with pytest.raises(AdminDependencyUnavailable):
        await service.revoke_user(repo.user["id"], actor_id="actor")


@pytest.mark.asyncio
async def test_admin_service_not_found_self_conflict_and_success_paths() -> None:
    """AdminService covers missing users, self-disable, updates returning False, and close."""
    repo = _FakeRepository()
    store = _FakeStore()
    keycloak = _FakeKeycloak()
    service = AdminService(
        repository=repo,
        session_store=store,  # type: ignore[arg-type]
        keycloak=keycloak,
    )

    repo.user = None  # type: ignore[assignment]
    with pytest.raises(AdminNotFound):
        await service.get_user("33333333-3333-3333-3333-333333333333")
    repo.user = _FakeRepository().user

    user = await service.get_user(repo.user["id"])
    assert user["external_id"] == "kc-user"

    repo.update_result = False
    with pytest.raises(AdminNotFound):
        await service.disable_user(repo.user["id"], actor_id="actor")
    with pytest.raises(AdminNotFound):
        await service.enable_user(repo.user["id"], actor_id="actor")

    repo.update_result = True
    keycloak.calls.clear()
    with pytest.raises(AdminConflict):
        await service.disable_user(repo.user["id"], actor_id=repo.user["id"])

    disabled, tokens_revoked, sessions_revoked = await service.disable_user(
        repo.user["id"], actor_id="actor"
    )
    assert disabled["is_active"] is False
    assert tokens_revoked is True
    assert sessions_revoked == 3
    assert keycloak.calls == ["kc-user"]

    enabled = await service.enable_user(repo.user["id"], actor_id="actor")
    assert enabled["is_active"] is True

    revoked_user, tokens_revoked, sessions_revoked = await service.revoke_user(
        repo.user["id"], actor_id="actor"
    )
    assert revoked_user["id"] == repo.user["id"]
    assert tokens_revoked is True
    assert sessions_revoked == 3

    rows, total = await service.list_users(limit=5, offset=1, search="kc")
    assert rows and total == 1
    rows, total = await service.list_activity(
        user_id=repo.user["id"],
        tool_name="ping",
        status="success",
        limit=5,
        offset=2,
    )
    assert rows and total == 1
    activity_user, rows, total = await service.get_user_activity(
        repo.user["id"], limit=5, offset=1
    )
    assert activity_user["id"] == repo.user["id"] and rows and total == 1

    owned_service = AdminService(keycloak=keycloak)
    await owned_service.close()


# ==============================================================================
# 3. Admin route validation, error mapping, and missing service
# ==============================================================================


class _FakeAdminService:
    def __init__(self) -> None:
        self.error: Exception | None = None
        self.calls: list[str] = []
        self.user = {
            "id": "00000000-0000-0000-0000-0000000000aa",
            "external_id": "target",
            "email": "target@example.com",
            "role": "user",
            "is_active": True,
            "created_at": "2026-01-01T00:00:00+00:00",
            "total_calls": 2,
            "last_activity": "2026-01-01T00:00:00+00:00",
        }

    async def close(self) -> None:
        return None

    def _check(self, name: str) -> None:
        self.calls.append(name)
        if self.error is not None:
            raise self.error

    async def list_users(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        self._check(f"list_users:{kwargs}")
        return [self.user], 1

    async def get_user(self, user_id: str) -> dict[str, Any]:
        self._check(f"get_user:{user_id}")
        return self.user

    async def get_user_activity(
        self,
        user_id: str,
        *,
        limit: int,
        offset: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        self._check(f"get_user_activity:{user_id}:{limit}:{offset}")
        return self.user, [{"id": "row"}], 1

    async def list_activity(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        self._check(f"list_activity:{kwargs}")
        return [{"id": "row"}], 1

    async def disable_user(
        self,
        user_id: str,
        *,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool, int]:
        self._check(f"disable_user:{user_id}:{actor_id}")
        return self.user, True, 2

    async def enable_user(self, user_id: str, *, actor_id: str) -> dict[str, Any]:
        self._check(f"enable_user:{user_id}:{actor_id}")
        return self.user

    async def revoke_user(
        self,
        user_id: str,
        *,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool, int]:
        self._check(f"revoke_user:{user_id}:{actor_id}")
        return self.user, True, 2


def _admin_test_client(
    service: _FakeAdminService | None,
) -> Any:
    app = create_app(
        token_validator=get_test_token_validator(),
        user_service=MockUserService(),
        admin_service=service,  # type: ignore[arg-type]
    )
    token = create_test_token(
        sub=f"phase9-admin-{uuid.uuid4().hex[:8]}",
        custom_claims={"realm_access": {"roles": ["admin"]}},
    )
    return TestClient(
        app,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    )


def test_admin_routes_success_paths() -> None:
    """Every admin endpoint returns its documented payload shape."""
    service = _FakeAdminService()
    target = service.user["id"]
    with _admin_test_client(service) as client:
        listed = client.get("/admin/users", params={"limit": 5, "offset": 1, "search": "tar"})
        assert listed.status_code == 200
        body = listed.json()
        assert body["total"] == 1 and body["limit"] == 5 and body["offset"] == 1

        detail = client.get(f"/admin/users/{target}")
        assert detail.status_code == 200 and detail.json()["user"]["id"] == target

        activity = client.get(
            f"/admin/users/{target}/activity",
            params={"limit": 10, "offset": 2},
        )
        assert activity.status_code == 200
        assert activity.json()["activity"] == [{"id": "row"}]

        audit = client.get(
            "/admin/audit",
            params={
                "user_id": target,
                "tool": "ping",
                "status": "success",
                "limit": 10,
                "offset": 3,
            },
        )
        assert audit.status_code == 200 and audit.json()["total"] == 1

        disabled = client.post(f"/admin/users/{target}/disable")
        assert disabled.status_code == 200
        assert disabled.json()["disabled"] is True
        assert disabled.json()["sessions_revoked"] == 2

        enabled = client.post(f"/admin/users/{target}/enable")
        assert enabled.status_code == 200 and enabled.json()["disabled"] is False

        revoked = client.post(f"/admin/users/{target}/revoke")
        assert revoked.status_code == 200 and revoked.json()["tokens_revoked"] is True


def test_admin_routes_reject_invalid_parameters() -> None:
    """Malformed pagination, text, UUID, and path parameters return 400."""
    service = _FakeAdminService()
    target = "00000000-0000-0000-0000-0000000000aa"
    with _admin_test_client(service) as client:
        bad_requests = [
            ("GET", "/admin/users?limit=abc"),
            ("GET", "/admin/users?limit=0"),
            ("GET", "/admin/users?limit=101"),
            ("GET", "/admin/users?offset=-1"),
            ("GET", "/admin/users?offset=1000001"),
            ("GET", "/admin/users?search=" + "x" * 101),
            ("GET", "/admin/users/not-a-uuid"),
            ("GET", f"/admin/users/{target}/activity?limit=0"),
            ("GET", f"/admin/users/{target}/activity?limit=201"),
            ("GET", "/admin/audit?user_id=not-a-uuid"),
            ("GET", "/admin/audit?user_id=" + "x" * 65),
            ("GET", "/admin/audit?tool=" + "x" * 101),
            ("GET", "/admin/audit?status=" + "x" * 21),
            ("GET", "/admin/audit?offset=abc"),
            ("POST", "/admin/users/not-a-uuid/disable"),
            ("POST", "/admin/users/not-a-uuid/enable"),
            ("POST", "/admin/users/not-a-uuid/revoke"),
        ]
        for method, path in bad_requests:
            response = client.request(method, path)
            assert response.status_code == 400, f"{method} {path}: {response.text}"
            assert response.json()["error"] == "invalid_request"


def test_admin_routes_map_service_errors() -> None:
    """Not-found, conflict, dependency, and unexpected errors map to HTTP codes."""
    target = "00000000-0000-0000-0000-0000000000aa"
    endpoints = [
        ("GET", "/admin/users"),
        ("GET", f"/admin/users/{target}"),
        ("GET", f"/admin/users/{target}/activity"),
        ("GET", "/admin/audit"),
        ("POST", f"/admin/users/{target}/disable"),
        ("POST", f"/admin/users/{target}/enable"),
        ("POST", f"/admin/users/{target}/revoke"),
    ]
    cases = [
        (AdminNotFound("missing"), 404, "not_found"),
        (AdminConflict("self"), 409, "conflict"),
        (AdminDependencyUnavailable("down"), 503, "admin_unavailable"),
        (RuntimeError("boom"), 500, "server_error"),
    ]
    service = _FakeAdminService()
    with _admin_test_client(service) as client:
        for error, status_code, code in cases:
            service.error = error
            for method, path in endpoints:
                response = client.request(method, path)
                assert response.status_code == status_code, f"{method} {path}: {response.text}"
                assert response.json()["error"] == code


def test_admin_routes_fail_closed_without_service() -> None:
    """All admin routes return 503 when the admin service is not configured."""
    target = "00000000-0000-0000-0000-0000000000aa"
    endpoints = [
        ("GET", "/admin/users"),
        ("GET", f"/admin/users/{target}"),
        ("GET", f"/admin/users/{target}/activity"),
        ("GET", "/admin/audit"),
        ("POST", f"/admin/users/{target}/disable"),
        ("POST", f"/admin/users/{target}/enable"),
        ("POST", f"/admin/users/{target}/revoke"),
    ]
    service = _FakeAdminService()
    with _admin_test_client(service) as client:
        client.app.state.admin_service = None  # type: ignore[union-attr]
        for method, path in endpoints:
            response = client.request(method, path)
            assert response.status_code == 503, f"{method} {path}: {response.text}"
            assert response.json()["error"] == "admin_unavailable"


def test_admin_route_helpers_require_authenticated_context() -> None:
    """Route helpers deny requests without a resolved authenticated user."""
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/admin/users",
        "headers": [],
        "query_string": b"",
        "state": {},
    }
    request = Request(scope)
    tokens = set_current_user(None)
    try:
        denied = _admin_denied(request)
        assert denied is not None and denied.status_code == 403
        with pytest.raises(AdminDependencyUnavailable):
            _actor_id(request)
    finally:
        reset_current_user(tokens)


# ==============================================================================
# 4. Admin repository and dedicated pool lifecycle
# ==============================================================================


def test_admin_db_missing_url_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ADMIN_DATABASE_URL the admin pool refuses to initialize."""

    async def run() -> None:
        await close_admin_db()
        monkeypatch.setattr(settings, "admin_database_url", None)
        with pytest.raises(AdminDatabaseUnavailable):
            init_admin_db()
        with pytest.raises(AdminDatabaseUnavailable):
            get_admin_session_factory()
        with pytest.raises(AdminDatabaseUnavailable):
            async with get_admin_transaction():
                pass  # pragma: no cover
        await close_admin_db()

    asyncio.run(run())


def test_admin_repository_edge_cases_and_ping() -> None:
    """Repository validates UUIDs, escapes search wildcards, and answers ping."""
    if not settings.admin_database_url:
        pytest.skip("ADMIN_DATABASE_URL is not configured")

    async def run() -> None:
        sub = f"phase9-repo-{uuid.uuid4().hex[:8]}"
        try:
            user = await UserService.get_or_create_user(
                {
                    "sub": sub,
                    "email": f"{sub}@example.com",
                    "realm_access": {"roles": []},
                }
            )
            await AdminRepository.set_active(user.id, True)
            assert await admin_ping() is True

            rows, total = await AdminRepository.list_users(
                limit=10,
                offset=0,
                search=sub,
            )
            assert total == 1 and rows[0]["id"] == user.id

            escaped_rows, escaped_total = await AdminRepository.list_users(search="%_\\")
            assert all(
                ("%_\\" in str(row["external_id"])) or ("%_\\" in str(row["email"]))
                for row in escaped_rows
            )
            assert escaped_total == len(escaped_rows)

            missing_id = str(uuid.uuid4())
            assert await AdminRepository.get_user(missing_id) is None
            assert await AdminRepository.set_active(missing_id, False) is False
            with pytest.raises(ValueError):
                await AdminRepository.get_user("not-a-uuid")

            rows, total = await AdminRepository.list_activity(
                user_id=user.id,
                tool_name="ping",
                status="success",
                limit=5,
                offset=0,
            )
            assert total == 0 and rows == []

            loaded = await AdminRepository.get_user(user.id)
            assert loaded is not None and loaded["external_id"] == sub

            session_rows, session_total = await AdminRepository.list_users(
                limit=1,
                offset=0,
                search=None,
            )
            assert len(session_rows) <= 1
            assert session_total >= 1
        finally:
            await close_admin_db()
            await close_db()

    asyncio.run(run())
