"""
Audit log repository.

Every statement runs through ``get_db_transaction`` as ``app_user`` with
``app.current_user_id`` set, so the existing Row-Level Security policies on
``audit_log`` are the final authority: a user can only insert and read rows for
themselves. No tokens, request bodies, or note/task content are ever written.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import text

from src.mcp_server.shared.db import get_db_transaction


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


class AuditRepository:
    """SQL access for the append-only audit log."""

    @staticmethod
    async def record(
        user_id: str | UUID,
        tool_name: str,
        status: str,
        duration_ms: int,
    ) -> None:
        """
        Append exactly one audit row.

        ``INSERT ... SELECT ... WHERE EXISTS`` avoids a foreign-key error when
        the caller is a synthetic identity that has no ``users`` row (a pattern
        used by several test suites). A real user always has a row, so the audit
        is written; a test-only identity simply records nothing.
        """
        async with get_db_transaction(str(user_id)) as session:
            await session.execute(
                text("""
                    INSERT INTO audit_log (user_id, tool_name, status, duration_ms)
                    SELECT CAST(:user_id AS UUID), :tool_name, :status, :duration_ms
                    WHERE EXISTS (
                        SELECT 1 FROM users WHERE id = CAST(:user_id AS UUID)
                    );
                """),
                {
                    "user_id": str(user_id),
                    "tool_name": tool_name,
                    "status": status,
                    "duration_ms": int(duration_ms),
                },
            )

    @staticmethod
    async def record_many(
        user_id: str | UUID,
        tool_names: list[str],
        status: str,
        duration_ms: int = 0,
    ) -> None:
        """Append one row per tool name inside a single transaction."""
        if not tool_names:
            return
        async with get_db_transaction(str(user_id)) as session:
            for tool_name in tool_names:
                await session.execute(
                    text("""
                        INSERT INTO audit_log (user_id, tool_name, status, duration_ms)
                        SELECT CAST(:user_id AS UUID), :tool_name, :status, :duration_ms
                        WHERE EXISTS (
                            SELECT 1 FROM users WHERE id = CAST(:user_id AS UUID)
                        );
                    """),
                    {
                        "user_id": str(user_id),
                        "tool_name": tool_name,
                        "status": status,
                        "duration_ms": int(duration_ms),
                    },
                )

    @staticmethod
    async def list_for_user(
        user_id: str | UUID,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return the newest audit rows owned by ``user_id``."""
        async with get_db_transaction(str(user_id)) as session:
            result = await session.execute(
                text("""
                    SELECT tool_name, status, duration_ms, created_at
                    FROM audit_log
                    WHERE user_id = :user_id
                    ORDER BY created_at DESC, id DESC
                    LIMIT :limit;
                """),
                {"user_id": str(user_id), "limit": limit},
            )
            return [
                {
                    "tool_name": row["tool_name"],
                    "status": row["status"],
                    "duration_ms": row["duration_ms"],
                    "created_at": _iso(row["created_at"]),
                }
                for row in result.mappings().all()
            ]
