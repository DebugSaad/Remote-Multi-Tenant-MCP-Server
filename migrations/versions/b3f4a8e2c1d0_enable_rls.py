"""enable_rls

Revision ID: b3f4a8e2c1d0
Revises: 77480ab6cb9a
Create Date: 2026-11-27 23:50:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b3f4a8e2c1d0'
down_revision: Union[str, Sequence[str], None] = '77480ab6cb9a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Enable and force Row-Level Security on notes, tasks, and audit_log
    op.execute("ALTER TABLE notes ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE notes FORCE ROW LEVEL SECURITY;")

    op.execute("ALTER TABLE tasks ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE tasks FORCE ROW LEVEL SECURITY;")

    op.execute("ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE audit_log FORCE ROW LEVEL SECURITY;")

    # 2. Tenant isolation policies for notes and tasks (single statement per execute for asyncpg)
    op.execute("""
        CREATE POLICY notes_tenant_isolation ON notes
            FOR ALL
            USING (owner_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid)
            WITH CHECK (owner_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid);
    """)

    op.execute("""
        CREATE POLICY tasks_tenant_isolation ON tasks
            FOR ALL
            USING (owner_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid)
            WITH CHECK (owner_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid);
    """)

    # 3. Audit log policies: users can only insert and read their own rows (admin access deferred to Phase 8)
    op.execute("""
        CREATE POLICY audit_log_select_own ON audit_log
            FOR SELECT
            USING (user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid);
    """)

    op.execute("""
        CREATE POLICY audit_log_insert_own ON audit_log
            FOR INSERT
            WITH CHECK (user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid);
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS audit_log_insert_own ON audit_log;")
    op.execute("DROP POLICY IF EXISTS audit_log_select_own ON audit_log;")
    op.execute("DROP POLICY IF EXISTS tasks_tenant_isolation ON tasks;")
    op.execute("DROP POLICY IF EXISTS notes_tenant_isolation ON notes;")

    op.execute("ALTER TABLE audit_log NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE audit_log DISABLE ROW LEVEL SECURITY;")

    op.execute("ALTER TABLE tasks NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE tasks DISABLE ROW LEVEL SECURITY;")

    op.execute("ALTER TABLE notes NO FORCE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE notes DISABLE ROW LEVEL SECURITY;")
