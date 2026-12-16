"""admin role grants and audit read policy

Revision ID: e1a2b3c4d5f6
Revises: c8f1a2b3d4e5
Create Date: 2026-12-12 00:00:00.000000

Phase 8 adds a dedicated ``app_admin`` pool. The role remains subject to
Row-Level Security; a narrow SELECT policy on ``audit_log`` exposes all audit
rows to that role only. ``notes`` and ``tasks`` stay inaccessible.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e1a2b3c4d5f6"
down_revision: Union[str, Sequence[str], None] = "c8f1a2b3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Least privilege for the admin role. Revoke first so a future broad
    #    grant cannot silently widen access.
    op.execute("REVOKE ALL ON notes FROM app_admin;")
    op.execute("REVOKE ALL ON tasks FROM app_admin;")
    op.execute("REVOKE ALL ON users FROM app_admin;")
    op.execute("REVOKE ALL ON audit_log FROM app_admin;")

    op.execute("GRANT USAGE ON SCHEMA public TO app_admin;")
    op.execute("GRANT SELECT ON users TO app_admin;")
    op.execute("GRANT UPDATE (is_active) ON users TO app_admin;")
    op.execute("GRANT SELECT ON audit_log TO app_admin;")

    # 2. Admin audit reads bypass the per-user policy through an explicit
    #    role-targeted policy, not a session flag and not BYPASSRLS.
    op.execute("DROP POLICY IF EXISTS audit_admin_read ON audit_log;")
    op.execute("""
        CREATE POLICY audit_admin_read ON audit_log
            FOR SELECT TO app_admin
            USING (true);
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS audit_admin_read ON audit_log;")
    op.execute("REVOKE ALL ON audit_log FROM app_admin;")
    op.execute("REVOKE ALL ON users FROM app_admin;")
    op.execute("REVOKE ALL ON notes FROM app_admin;")
    op.execute("REVOKE ALL ON tasks FROM app_admin;")
