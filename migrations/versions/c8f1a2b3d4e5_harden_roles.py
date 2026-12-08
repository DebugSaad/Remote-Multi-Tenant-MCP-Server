"""harden app roles for row-level security

Revision ID: c8f1a2b3d4e5
Revises: b3f4a8e2c1d0
Create Date: 2026-12-08 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c8f1a2b3d4e5"
down_revision: Union[str, Sequence[str], None] = "b3f4a8e2c1d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Remove ownership escape hatches and keep app privileges minimal."""
    # RLS must apply to both application roles. The owner exception is handled
    # separately by FORCE ROW LEVEL SECURITY on protected tables.
    op.execute("ALTER ROLE app_user NOBYPASSRLS;")
    op.execute("ALTER ROLE app_admin NOBYPASSRLS;")

    # app_user and app_admin must not be able to create objects in the public
    # schema. Otherwise they can become table owners and bypass RLS.
    op.execute("REVOKE CREATE ON SCHEMA public FROM app_user;")
    op.execute("REVOKE CREATE ON SCHEMA public FROM app_admin;")
    op.execute("GRANT USAGE ON SCHEMA public TO app_user;")
    op.execute("GRANT USAGE ON SCHEMA public TO app_admin;")

    # JIT user provisioning needs SELECT, INSERT, and UPDATE on users.
    # DELETE is intentionally not granted.
    op.execute("GRANT SELECT, INSERT, UPDATE ON users TO app_user;")
    op.execute("REVOKE DELETE ON users FROM app_user;")

    # Audit rows are append-only for the application role.
    op.execute("REVOKE UPDATE, DELETE ON audit_log FROM app_user;")
    op.execute("GRANT SELECT, INSERT ON audit_log TO app_user;")


def downgrade() -> None:
    """Restore the previous, broader role setup."""
    op.execute("REVOKE INSERT, UPDATE ON users FROM app_user;")
    op.execute("GRANT CREATE ON SCHEMA public TO app_user;")
    op.execute("GRANT CREATE ON SCHEMA public TO app_admin;")
    op.execute("GRANT UPDATE, DELETE ON audit_log TO app_user;")
