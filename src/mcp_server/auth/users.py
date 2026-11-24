"""
User identity and persistence service (Phase 3).
Handles JIT (Just-In-Time) provisioning and upserting of users from OAuth 2.1 tokens.
Enforces active status check (is_active).
"""

import logging
from typing import Any
from sqlalchemy import text

from src.mcp_server.config import settings
from src.mcp_server.shared.context import AuthenticatedUser
from src.mcp_server.shared.db import get_session_factory

logger = logging.getLogger(__name__)


class UserDisabledError(Exception):
    """Raised when an authenticated user has is_active = false."""

    def __init__(self, message: str = "User account is disabled"):
        super().__init__(message)
        self.message = message


class UserService:
    """Service for resolving, upserting, and validating tenant users in PostgreSQL."""

    @staticmethod
    async def get_or_create_user(claims: dict[str, Any]) -> AuthenticatedUser:
        """
        Extract identity from verified token claims and upsert the user row in PostgreSQL.

        - external_id: token's 'sub' claim
        - email: token's 'email' claim (if present)
        - role: 'admin' if admin_role_name is in token realm roles, else 'user'
        - is_active: checked; raises UserDisabledError if False

        Returns:
            AuthenticatedUser: The database record containing internal user UUID.

        Raises:
            UserDisabledError: If user exists and is_active is False.
            ValueError: If 'sub' claim is missing.
        """
        sub = str(claims.get("sub", "")).strip()
        if not sub:
            raise ValueError("Token claims missing required 'sub' identity claim")

        email = claims.get("email")

        # Determine role from Keycloak realm_access roles
        realm_access = claims.get("realm_access") or {}
        roles = realm_access.get("roles", []) if isinstance(realm_access, dict) else []
        role = "admin" if settings.admin_role_name in roles else "user"

        factory = get_session_factory()
        async with factory() as session:
            async with session.begin():
                # Fast read path: avoid write locks when user exists with unchanged metadata
                select_sql = text("""
                    SELECT id, external_id, email, role, is_active
                    FROM users
                    WHERE external_id = :external_id;
                """)
                existing = (await session.execute(select_sql, {"external_id": sub})).mappings().first()

                if existing and existing["role"] == role and (email is None or existing["email"] == email):
                    row = existing
                else:
                    # Upsert: insert on first request; update email/role when changed; preserve is_active
                    upsert_sql = text("""
                        INSERT INTO users (external_id, email, role, is_active)
                        VALUES (:external_id, :email, :role, true)
                        ON CONFLICT (external_id) DO UPDATE
                        SET email = COALESCE(EXCLUDED.email, users.email),
                            role = EXCLUDED.role
                        RETURNING id, external_id, email, role, is_active;
                    """)
                    result = await session.execute(
                        upsert_sql,
                        {
                            "external_id": sub,
                            "email": email,
                            "role": role,
                        },
                    )
                    row = result.mappings().one()

                user = AuthenticatedUser(
                    id=str(row["id"]),
                    external_id=row["external_id"],
                    email=row["email"],
                    role=row["role"],
                    is_active=bool(row["is_active"]),
                )

                if not user.is_active:
                    logger.warning("Rejected inactive user external_id=%s, id=%s", sub, user.id)
                    raise UserDisabledError(f"User account '{sub}' is disabled")

                return user
