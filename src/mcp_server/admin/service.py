"""
Administrative use cases.

The routes only check that the caller is an admin. All database work happens
through ``AdminRepository`` on the dedicated ``app_admin`` pool, and every
operation that can revoke access fails closed when Redis is unavailable.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from src.mcp_server.admin.db import AdminDatabaseUnavailable
from src.mcp_server.admin.keycloak import KeycloakAdminClient, KeycloakAdminError
from src.mcp_server.admin.repository import AdminRepository
from src.mcp_server.config import settings
from src.mcp_server.sessions.store import RedisSessionStore, SessionStoreUnavailable

logger = logging.getLogger(__name__)


class AdminNotFound(LookupError):
    """Raised when an admin targets a user that does not exist."""


class AdminConflict(RuntimeError):
    """Raised when an admin action would lock out the acting admin."""


class AdminDependencyUnavailable(RuntimeError):
    """Raised when a fail-closed dependency (Redis, admin DB, Keycloak) is down."""


class SupportsRevocation(Protocol):
    async def revoke_user_sessions(self, external_id: str) -> bool: ...


class AdminService:
    """User inspection, disabling, and revocation on the admin pool."""

    def __init__(
        self,
        *,
        repository: AdminRepository | None = None,
        session_store: RedisSessionStore | None = None,
        keycloak: SupportsRevocation | None = None,
    ) -> None:
        self.repository = repository or AdminRepository()
        self.session_store = session_store or RedisSessionStore(
            settings.redis_url,
            ttl_seconds=settings.session_ttl_seconds,
            max_events=settings.session_event_buffer_max,
        )
        self._owns_store = session_store is None
        self.keycloak = keycloak or KeycloakAdminClient()

    async def close(self) -> None:
        """Close the private session store, if this service created it."""
        if self._owns_store:
            await self.session_store.close()

    async def _ensure_available(self) -> None:
        """Fail closed when Redis (the shared revocation channel) is down."""
        try:
            await self.session_store.ping()
        except SessionStoreUnavailable as exc:
            raise AdminDependencyUnavailable("Admin operations require Redis") from exc

    async def list_users(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        search: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        await self._ensure_available()
        try:
            return await self.repository.list_users(
                limit=limit,
                offset=offset,
                search=search,
            )
        except AdminDatabaseUnavailable as exc:
            raise AdminDependencyUnavailable(str(exc)) from exc

    async def get_user(self, user_id: str) -> dict[str, Any]:
        await self._ensure_available()
        try:
            user = await self.repository.get_user(user_id)
        except AdminDatabaseUnavailable as exc:
            raise AdminDependencyUnavailable(str(exc)) from exc
        if user is None:
            raise AdminNotFound("User not found")
        return user

    async def get_user_activity(
        self,
        user_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        user = await self.get_user(user_id)
        try:
            rows, total = await self.repository.list_activity(
                user_id=user_id,
                limit=limit,
                offset=offset,
            )
        except AdminDatabaseUnavailable as exc:
            raise AdminDependencyUnavailable(str(exc)) from exc
        return user, rows, total

    async def list_activity(
        self,
        *,
        user_id: str | None = None,
        tool_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        await self._ensure_available()
        try:
            return await self.repository.list_activity(
                user_id=user_id,
                tool_name=tool_name,
                status=status,
                limit=limit,
                offset=offset,
            )
        except AdminDatabaseUnavailable as exc:
            raise AdminDependencyUnavailable(str(exc)) from exc

    async def _revoke_access(self, user: dict[str, Any]) -> tuple[bool, int]:
        """Log out Keycloak sessions, then remove Redis sessions."""
        try:
            tokens_revoked = await self.keycloak.revoke_user_sessions(user["external_id"])
        except KeycloakAdminError as exc:
            raise AdminDependencyUnavailable(
                "Token revocation is unavailable"
            ) from exc

        try:
            sessions_revoked = await self.session_store.delete_all_for_user(user["id"])
        except SessionStoreUnavailable as exc:
            raise AdminDependencyUnavailable(
                "Session revocation is unavailable"
            ) from exc
        return tokens_revoked, sessions_revoked

    async def disable_user(
        self,
        user_id: str,
        *,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool, int]:
        """Disable a user and immediately revoke their sessions and tokens."""
        await self._ensure_available()
        user = await self.get_user(user_id)
        if user["id"] == str(actor_id):
            raise AdminConflict("Administrators cannot disable their own account")

        tokens_revoked, sessions_revoked = await self._revoke_access(user)

        try:
            updated = await self.repository.set_active(user["id"], False)
        except AdminDatabaseUnavailable as exc:
            raise AdminDependencyUnavailable(str(exc)) from exc
        if not updated:
            raise AdminNotFound("User not found")

        refreshed = await self.get_user(user["id"])
        logger.warning(
            "Admin %s disabled user %s (sessions=%d, tokens=%s)",
            actor_id,
            user["id"],
            sessions_revoked,
            tokens_revoked,
        )
        return refreshed, tokens_revoked, sessions_revoked

    async def enable_user(self, user_id: str, *, actor_id: str) -> dict[str, Any]:
        """Re-enable a previously disabled user."""
        await self._ensure_available()
        user = await self.get_user(user_id)

        try:
            updated = await self.repository.set_active(user["id"], True)
        except AdminDatabaseUnavailable as exc:
            raise AdminDependencyUnavailable(str(exc)) from exc
        if not updated:
            raise AdminNotFound("User not found")

        logger.warning("Admin %s enabled user %s", actor_id, user["id"])
        return await self.get_user(user["id"])

    async def revoke_user(
        self,
        user_id: str,
        *,
        actor_id: str,
    ) -> tuple[dict[str, Any], bool, int]:
        """Revoke a user's Keycloak sessions and Redis sessions without disabling."""
        await self._ensure_available()
        user = await self.get_user(user_id)
        tokens_revoked, sessions_revoked = await self._revoke_access(user)
        logger.warning(
            "Admin %s revoked access for user %s (sessions=%d, tokens=%s)",
            actor_id,
            user["id"],
            sessions_revoked,
            tokens_revoked,
        )
        return user, tokens_revoked, sessions_revoked
