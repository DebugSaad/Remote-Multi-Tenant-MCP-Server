"""
Phase 4 database-level Row-Level Security tests.

These tests connect directly as app_user and intentionally omit owner_id
filters. They prove that PostgreSQL RLS, not only the repository WHERE clause,
prevents cross-tenant access.

The application-role tests require the migrations to be applied first.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from src.mcp_server.config import settings

pytestmark = pytest.mark.asyncio


def _app_engine() -> AsyncEngine:
    """Return an engine connected as the RLS-restricted application role."""
    return create_async_engine(settings.database_url, pool_pre_ping=True)


def _migration_engine() -> AsyncEngine:
    """Return an engine connected as the migration/owner role."""
    return create_async_engine(settings.migration_database_url, pool_pre_ping=True)


async def _set_current_user(conn, user_id: str) -> None:
    """Set the transaction-local RLS identity."""
    await conn.execute(
        text("SELECT set_config('app.current_user_id', :uid, true)"),
        {"uid": str(user_id)},
    )


async def _seed_user(engine: AsyncEngine, user_id: uuid.UUID, suffix: str) -> None:
    """Insert a tenant user as the migration role."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO users (id, external_id, email, role, is_active)
                VALUES (:id, :external_id, :email, 'user', true)
                """
            ),
            {
                "id": user_id,
                "external_id": f"rls-test-{suffix}-{user_id.hex[:8]}",
                "email": f"{suffix}-{user_id.hex[:8]}@example.com",
            },
        )


async def _insert_note(
    engine: AsyncEngine,
    actor_id: uuid.UUID,
    owner_id: uuid.UUID,
    title: str,
) -> uuid.UUID:
    """Insert a note while acting as actor_id."""
    async with engine.begin() as conn:
        await _set_current_user(conn, actor_id)
        result = await conn.execute(
            text(
                """
                INSERT INTO notes (owner_id, title, content)
                VALUES (:owner_id, :title, '')
                RETURNING id
                """
            ),
            {"owner_id": owner_id, "title": title},
        )
        return result.scalar_one()


async def _insert_task(
    engine: AsyncEngine,
    actor_id: uuid.UUID,
    owner_id: uuid.UUID,
    title: str,
) -> uuid.UUID:
    """Insert a task while acting as actor_id."""
    async with engine.begin() as conn:
        await _set_current_user(conn, actor_id)
        result = await conn.execute(
            text(
                """
                INSERT INTO tasks (owner_id, title, status)
                VALUES (:owner_id, :title, 'open')
                RETURNING id
                """
            ),
            {"owner_id": owner_id, "title": title},
        )
        return result.scalar_one()


async def _visible_ids(
    engine: AsyncEngine,
    user_id: uuid.UUID,
    table: str,
) -> set[uuid.UUID]:
    """Select all IDs from a protected table with no application owner filter."""
    if table not in {"notes", "tasks"}:
        raise ValueError(f"Unsupported RLS table: {table}")

    async with engine.begin() as conn:
        await _set_current_user(conn, user_id)
        result = await conn.execute(text(f"SELECT id FROM {table}"))
        return {row[0] for row in result.all()}


async def _cleanup(
    engine: AsyncEngine,
    user_ids: Sequence[uuid.UUID],
) -> None:
    """Remove test rows and users using the migration role."""
    if not user_ids:
        return

    async with engine.begin() as conn:
        for user_id in user_ids:
            await conn.execute(
                text("DELETE FROM notes WHERE owner_id = :uid"),
                {"uid": user_id},
            )
            await conn.execute(
                text("DELETE FROM tasks WHERE owner_id = :uid"),
                {"uid": user_id},
            )
            await conn.execute(
                text("DELETE FROM audit_log WHERE user_id = :uid"),
                {"uid": user_id},
            )
            await conn.execute(
                text("DELETE FROM users WHERE id = :uid"),
                {"uid": user_id},
            )


async def test_rls_blocks_cross_tenant_read_write_delete() -> None:
    """RLS alone must isolate rows even when the application filter is removed."""
    app_engine = _app_engine()
    admin_engine = _migration_engine()
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    user_ids = (user_a, user_b)

    try:
        await _seed_user(admin_engine, user_a, "a")
        await _seed_user(admin_engine, user_b, "b")

        note_a = await _insert_note(app_engine, user_a, user_a, "RLS note A")
        note_b = await _insert_note(app_engine, user_b, user_b, "RLS note B")
        task_a = await _insert_task(app_engine, user_a, user_a, "RLS task A")
        task_b = await _insert_task(app_engine, user_b, user_b, "RLS task B")

        # No WHERE owner_id is used below. RLS must still hide the other tenant.
        assert await _visible_ids(app_engine, user_a, "notes") == {note_a}
        assert await _visible_ids(app_engine, user_b, "notes") == {note_b}
        assert await _visible_ids(app_engine, user_a, "tasks") == {task_a}
        assert await _visible_ids(app_engine, user_b, "tasks") == {task_b}

        # With no identity setting at all, protected tables expose zero rows.
        async with app_engine.connect() as conn:
            notes_count = (
                await conn.execute(text("SELECT count(*) FROM notes"))
            ).scalar_one()
            tasks_count = (
                await conn.execute(text("SELECT count(*) FROM tasks"))
            ).scalar_one()
        assert notes_count == 0
        assert tasks_count == 0

        # Cross-tenant update and delete affect zero rows through RLS.
        async with app_engine.begin() as conn:
            await _set_current_user(conn, user_a)
            update_result = await conn.execute(
                text("UPDATE notes SET title = 'hacked' WHERE id = :id"),
                {"id": note_b},
            )
            delete_result = await conn.execute(
                text("DELETE FROM notes WHERE id = :id"),
                {"id": note_b},
            )
        assert update_result.rowcount == 0
        assert delete_result.rowcount == 0

        # Cross-tenant insert is rejected by the WITH CHECK policy.
        with pytest.raises(DBAPIError):
            async with app_engine.begin() as conn:
                await _set_current_user(conn, user_a)
                await conn.execute(
                    text(
                        """
                        INSERT INTO notes (owner_id, title, content)
                        VALUES (:owner_id, 'forbidden note', '')
                        """
                    ),
                    {"owner_id": user_b},
                )

        # User B's original rows must still exist and be unchanged.
        assert await _visible_ids(app_engine, user_b, "notes") == {note_b}
        async with admin_engine.connect() as conn:
            unchanged = (
                await conn.execute(
                    text("SELECT title FROM notes WHERE id = :id"),
                    {"id": note_b},
                )
            ).scalar_one()
        assert unchanged == "RLS note B"
    finally:
        try:
            await _cleanup(admin_engine, user_ids)
        finally:
            await app_engine.dispose()
            await admin_engine.dispose()


async def test_current_user_setting_is_transaction_local() -> None:
    """The RLS identity must disappear when the transaction ends."""
    app_engine = _app_engine()
    probe_user = uuid.uuid4()

    try:
        async with app_engine.connect() as conn:
            async with conn.begin():
                await _set_current_user(conn, probe_user)
                inside = (
                    await conn.execute(
                        text("SELECT current_setting('app.current_user_id', true)")
                    )
                ).scalar_one()
                assert inside == str(probe_user)

            # Same physical connection, new transaction. The local setting is gone.
            # PostgreSQL may report an empty string rather than NULL after a
            # local custom setting is released, so assert that the old identity
            # is not retained and that the policy expression resolves to NULL.
            after_commit = (
                await conn.execute(
                    text("SELECT current_setting('app.current_user_id', true)")
                )
            ).scalar_one()
            normalized = (
                await conn.execute(
                    text(
                        "SELECT NULLIF(current_setting('app.current_user_id', true), '')"
                    )
                )
            ).scalar_one()
            assert after_commit != str(probe_user)
            assert after_commit in (None, "")
            assert normalized is None
    finally:
        await app_engine.dispose()


async def test_app_roles_and_protected_tables_are_hardened() -> None:
    """Roles must not bypass RLS, and protected tables must be owned elsewhere."""
    admin_engine = _migration_engine()

    try:
        async with admin_engine.connect() as conn:
            roles = (
                await conn.execute(
                    text(
                        """
                        SELECT rolname, rolsuper, rolbypassrls
                        FROM pg_roles
                        WHERE rolname IN ('app_user', 'app_admin')
                        ORDER BY rolname
                        """
                    )
                )
            ).mappings().all()
            assert [row["rolname"] for row in roles] == ["app_admin", "app_user"]
            for role in roles:
                assert role["rolsuper"] is False
                assert role["rolbypassrls"] is False

            can_create = (
                await conn.execute(
                    text(
                        "SELECT has_schema_privilege('app_user', 'public', 'CREATE')"
                    )
                )
            ).scalar_one()
            assert can_create is False

            tables = (
                await conn.execute(
                    text(
                        """
                        SELECT
                            c.relname AS tablename,
                            pg_get_userbyid(c.relowner) AS tableowner,
                            c.relrowsecurity AS rowsecurity,
                            c.relforcerowsecurity AS forcerowsecurity
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relname IN ('notes', 'tasks', 'audit_log')
                        ORDER BY c.relname
                        """
                    )
                )
            ).mappings().all()
            assert [row["tablename"] for row in tables] == ["audit_log", "notes", "tasks"]
            for table in tables:
                assert table["rowsecurity"] is True
                assert table["forcerowsecurity"] is True
                assert table["tableowner"] != "app_user"
    finally:
        await admin_engine.dispose()
