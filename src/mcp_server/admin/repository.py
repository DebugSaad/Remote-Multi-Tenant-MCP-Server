"""
SQL access for administrative inspection and account control.

Every statement here runs on the dedicated ``app_admin`` pool. The role can
read all ``users`` and ``audit_log`` rows, but it cannot read or write tenant
notes or tasks.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import text

from src.mcp_server.admin.db import get_admin_transaction


def _uuid(value: str | UUID) -> str:
    """Validate and normalise a UUID string used as a bound parameter."""
    return str(UUID(str(value)))


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


class AdminRepository:
    """Read-only user/audit inspection plus the single is_active write."""

    @staticmethod
    async def list_users(
        *,
        limit: int = 20,
        offset: int = 0,
        search: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return one page of users with usage counts, plus the total count."""
        pattern: str | None = None
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"

        async with get_admin_transaction() as session:
            total = await session.scalar(
                text("""
                    SELECT COUNT(*)
                    FROM users
                    WHERE CAST(:pattern AS TEXT) IS NULL
                       OR external_id ILIKE :pattern ESCAPE '\\'
                       OR email ILIKE :pattern ESCAPE '\\';
                """),
                {"pattern": pattern},
            )

            rows = await session.execute(
                text("""
                    SELECT u.id,
                           u.external_id,
                           u.email,
                           u.role,
                           u.is_active,
                           u.created_at,
                           COUNT(a.id) AS total_calls,
                           MAX(a.created_at) AS last_activity
                    FROM users u
                    LEFT JOIN audit_log a ON a.user_id = u.id
                    WHERE CAST(:pattern AS TEXT) IS NULL
                       OR u.external_id ILIKE :pattern ESCAPE '\\'
                       OR u.email ILIKE :pattern ESCAPE '\\'
                    GROUP BY u.id
                    ORDER BY u.created_at DESC
                    LIMIT :limit OFFSET :offset;
                """),
                {"pattern": pattern, "limit": limit, "offset": offset},
            )

            return (
                [
                    {
                        "id": str(row["id"]),
                        "external_id": row["external_id"],
                        "email": row["email"],
                        "role": row["role"],
                        "is_active": bool(row["is_active"]),
                        "created_at": _iso(row["created_at"]),
                        "total_calls": int(row["total_calls"]),
                        "last_activity": _iso(row["last_activity"]),
                    }
                    for row in rows.mappings().all()
                ],
                int(total or 0),
            )

    @staticmethod
    async def get_user(user_id: str | UUID) -> dict[str, Any] | None:
        """Return one user and its usage summary, or None when missing."""
        async with get_admin_transaction() as session:
            result = await session.execute(
                text("""
                    SELECT u.id,
                           u.external_id,
                           u.email,
                           u.role,
                           u.is_active,
                           u.created_at,
                           COUNT(a.id) AS total_calls,
                           MAX(a.created_at) AS last_activity
                    FROM users u
                    LEFT JOIN audit_log a ON a.user_id = u.id
                    WHERE u.id = :user_id
                    GROUP BY u.id;
                """),
                {"user_id": _uuid(user_id)},
            )
            row = result.mappings().first()
            if row is None:
                return None
            return {
                "id": str(row["id"]),
                "external_id": row["external_id"],
                "email": row["email"],
                "role": row["role"],
                "is_active": bool(row["is_active"]),
                "created_at": _iso(row["created_at"]),
                "total_calls": int(row["total_calls"]),
                "last_activity": _iso(row["last_activity"]),
            }

    @staticmethod
    async def list_activity(
        *,
        user_id: str | UUID | None = None,
        tool_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return system-wide or per-user audit rows, newest first."""
        params: dict[str, Any] = {
            "user_id": _uuid(user_id) if user_id is not None else None,
            "tool_name": tool_name,
            "status": status,
            "limit": limit,
            "offset": offset,
        }

        async with get_admin_transaction() as session:
            total = await session.scalar(
                text("""
                    SELECT COUNT(*)
                    FROM audit_log
                    WHERE (CAST(:user_id AS UUID) IS NULL OR user_id = :user_id)
                      AND (CAST(:tool_name AS TEXT) IS NULL OR tool_name = :tool_name)
                      AND (CAST(:status AS TEXT) IS NULL OR status = :status);
                """),
                params,
            )

            rows = await session.execute(
                text("""
                    SELECT id, user_id, tool_name, status, duration_ms, created_at
                    FROM audit_log
                    WHERE (CAST(:user_id AS UUID) IS NULL OR user_id = :user_id)
                      AND (CAST(:tool_name AS TEXT) IS NULL OR tool_name = :tool_name)
                      AND (CAST(:status AS TEXT) IS NULL OR status = :status)
                    ORDER BY created_at DESC, id DESC
                    LIMIT :limit OFFSET :offset;
                """),
                params,
            )

            return (
                [
                    {
                        "id": str(row["id"]),
                        "user_id": str(row["user_id"]),
                        "tool_name": row["tool_name"],
                        "status": row["status"],
                        "duration_ms": row["duration_ms"],
                        "created_at": _iso(row["created_at"]),
                    }
                    for row in rows.mappings().all()
                ],
                int(total or 0),
            )

    @staticmethod
    async def set_active(user_id: str | UUID, is_active: bool) -> bool:
        """Set ``users.is_active`` and return True when a row was updated."""
        async with get_admin_transaction() as session:
            result = await session.execute(
                text("""
                    UPDATE users
                    SET is_active = :is_active
                    WHERE id = :user_id
                    RETURNING id;
                """),
                {"user_id": _uuid(user_id), "is_active": is_active},
            )
            return result.first() is not None
