"""
Notes repository.
The only code in the notes module that writes SQL.
Manages database operations and RLS transaction boundaries.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text

from src.mcp_server.shared.db import get_db_transaction


class NotesRepository:
    """Repository handling SQL operations and transactions for the notes table."""

    @staticmethod
    async def create_note(
        user_id: str | UUID,
        title: str,
        content: str = "",
    ) -> dict[str, str]:
        """Insert a new note owned by user_id within a transaction and return its ID."""
        async with get_db_transaction(str(user_id)) as session:
            query = text("""
                INSERT INTO notes (owner_id, title, content)
                VALUES (:user_id, :title, :content)
                RETURNING id;
            """)
            result = await session.execute(
                query,
                {
                    "user_id": str(user_id),
                    "title": title,
                    "content": content,
                },
            )
            row = result.mappings().one()
            return {"id": str(row["id"])}

    @staticmethod
    async def list_notes(
        user_id: str | UUID,
        query: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List notes belonging to user_id, optionally filtered by search text."""
        async with get_db_transaction(str(user_id)) as session:
            params: dict[str, Any] = {
                "user_id": str(user_id),
                "limit": limit,
            }
            where_clauses = ["owner_id = :user_id"]

            if query:
                escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                where_clauses.append("(title ILIKE :search ESCAPE '\\' OR content ILIKE :search ESCAPE '\\')")
                params["search"] = f"%{escaped}%"

            sql_str = f"""
                SELECT id, title, created_at
                FROM notes
                WHERE {" AND ".join(where_clauses)}
                ORDER BY created_at DESC
                LIMIT :limit;
            """
            result = await session.execute(text(sql_str), params)
            return [
                {
                    "id": str(r["id"]),
                    "title": r["title"],
                    "created_at": r["created_at"].isoformat(),
                }
                for r in result.mappings().all()
            ]

    @staticmethod
    async def get_note(
        user_id: str | UUID,
        note_id: str | UUID,
    ) -> dict[str, Any] | None:
        """Fetch a single note by id and user_id. Returns None if not found or not owned."""
        async with get_db_transaction(str(user_id)) as session:
            sql = text("""
                SELECT id, owner_id, title, content, created_at, updated_at
                FROM notes
                WHERE id = :note_id AND owner_id = :user_id;
            """)
            result = await session.execute(
                sql,
                {
                    "note_id": str(note_id),
                    "user_id": str(user_id),
                },
            )
            row = result.mappings().first()
            if not row:
                return None
            return {
                "id": str(row["id"]),
                "owner_id": str(row["owner_id"]),
                "title": row["title"],
                "content": row["content"],
                "created_at": row["created_at"].isoformat(),
                "updated_at": row["updated_at"].isoformat(),
            }

    @staticmethod
    async def delete_note(
        user_id: str | UUID,
        note_id: str | UUID,
    ) -> bool:
        """Delete a note by id and user_id. Returns True if deleted, False if not found."""
        async with get_db_transaction(str(user_id)) as session:
            sql = text("""
                DELETE FROM notes
                WHERE id = :note_id AND owner_id = :user_id
                RETURNING id;
            """)
            result = await session.execute(
                sql,
                {
                    "note_id": str(note_id),
                    "user_id": str(user_id),
                },
            )
            row = result.first()
            return row is not None


# Alias for backwards compatibility
NotesService = NotesRepository
