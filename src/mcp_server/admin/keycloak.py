"""
Keycloak Admin API client used for token and session revocation.

The MCP server validates tokens locally against JWKS. Granting an admin the
ability to cut a user off immediately therefore needs two actions:

1. ``is_active = false`` in Postgres, checked on every request; and
2. logout of the user's Keycloak sessions through the Admin REST API.

Already-issued access tokens remain valid until their short lifetime ends, but
the per-request ``is_active`` check rejects them immediately. Logging out the
Keycloak session also prevents the client from refreshing.
"""

from __future__ import annotations

import logging
from urllib.parse import quote, urlsplit

import httpx

from src.mcp_server.config import settings

logger = logging.getLogger(__name__)


class KeycloakAdminError(RuntimeError):
    """Raised when Keycloak session revocation cannot be completed."""


def _admin_base_url() -> str:
    if settings.keycloak_admin_url:
        return settings.keycloak_admin_url.rstrip("/")

    parts = urlsplit(settings.auth_issuer_url.rstrip("/"))
    realm = parts.path.rstrip("/").rsplit("/", 1)[-1] or "mcp"
    return f"{parts.scheme}://{parts.netloc}/admin/realms/{realm}"


def _token_url() -> str:
    parts = urlsplit(settings.auth_issuer_url)
    return (
        f"{parts.scheme}://{parts.netloc}/realms/"
        f"{settings.keycloak_admin_realm}/protocol/openid-connect/token"
    )


class KeycloakAdminClient:
    """Small, purpose-built wrapper around the Keycloak Admin API."""

    def __init__(self, *, timeout: float | None = None) -> None:
        self.timeout = timeout or settings.admin_request_timeout_seconds

    @property
    def configured(self) -> bool:
        return bool(settings.keycloak_admin_password)

    async def _get_admin_token(self, client: httpx.AsyncClient) -> str:
        if not self.configured:
            raise KeycloakAdminError("Keycloak admin credentials are not configured")

        response = await client.post(
            _token_url(),
            data={
                "grant_type": "password",
                "client_id": settings.keycloak_admin_client_id,
                "username": settings.keycloak_admin_user,
                "password": settings.keycloak_admin_password,
            },
        )
        if response.status_code != 200:
            raise KeycloakAdminError(
                f"Keycloak admin token request failed with {response.status_code}"
            )
        token = response.json().get("access_token")
        if not token:
            raise KeycloakAdminError("Keycloak admin token response did not include a token")
        return str(token)

    async def _find_user_id(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        external_id: str,
    ) -> str | None:
        """Resolve a token ``sub`` (Keycloak user UUID) or a username."""
        base = _admin_base_url()
        encoded = quote(str(external_id), safe="")

        # Real tokens use the Keycloak user UUID as sub.
        response = await client.get(f"{base}/users/{encoded}", headers=headers)
        if response.status_code == 200:
            value = response.json().get("id")
            return str(value) if value else None
        if response.status_code not in (400, 404):
            raise KeycloakAdminError(
                f"Keycloak user lookup failed with {response.status_code}"
            )

        # Compatibility for deployments that use an external subject claim.
        response = await client.get(
            f"{base}/users",
            params={"username": str(external_id), "exact": "true"},
            headers=headers,
        )
        if response.status_code != 200:
            raise KeycloakAdminError(
                f"Keycloak user search failed with {response.status_code}"
            )
        users = response.json()
        if not isinstance(users, list) or not users:
            return None
        value = users[0].get("id")
        return str(value) if value else None

    async def revoke_user_sessions(self, external_id: str) -> bool:
        """
        Log out every Keycloak session for a user.

        Returns True when a session was revoked, False when the user does not
        exist in Keycloak. Raises ``KeycloakAdminError`` on any failure so
        callers can fail closed.
        """
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            token = await self._get_admin_token(client)
            headers = {"Authorization": f"Bearer {token}"}
            user_id = await self._find_user_id(client, headers, external_id)
            if user_id is None:
                logger.info("Keycloak user %s not found; no sessions to revoke", external_id)
                return False

            response = await client.post(
                f"{_admin_base_url()}/users/{quote(user_id, safe='')}/logout",
                headers=headers,
            )
            if response.status_code not in (200, 204):
                raise KeycloakAdminError(
                    f"Keycloak logout failed with {response.status_code}"
                )
            logger.info("Revoked Keycloak sessions for user %s", external_id)
            return True
