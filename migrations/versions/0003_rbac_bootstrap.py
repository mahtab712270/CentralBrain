"""Phase 8: RBAC roles and first-run bootstrap metadata.

Revision ID: 0003_rbac_bootstrap
Revises: 0002_phase5_runtime
Create Date: 2026-11-23

Additive only. Existing users, tokens, and memberships are not modified:
the users.role CHECK is widened to add 'admin' and 'service', two nullable
audit columns are added to users, and a small system_meta key/value table
records install and bootstrap facts. Do not run against host port 5432.

Downgrade refuses while any user still has role 'admin' or 'service', so a
rollback can never silently change someone's access.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_rbac_bootstrap"
down_revision: str | None = "0002_phase5_runtime"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
        ALTER TABLE users
            ADD CONSTRAINT users_role_check
            CHECK (role IN ('super_admin', 'admin', 'user', 'service'));

        ALTER TABLE users ADD COLUMN IF NOT EXISTS granted_by BIGINT NULL;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS role_changed_at TIMESTAMPTZ NULL;

        CREATE TABLE IF NOT EXISTS system_meta (
            key TEXT PRIMARY KEY,
            value JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX IF NOT EXISTS idx_audit_log_project ON audit_log (project, at DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM users WHERE role IN ('admin', 'service')) THEN
                RAISE EXCEPTION
                    'Refusing downgrade: users with role admin/service exist; change them first';
            END IF;
        END $$;

        DROP INDEX IF EXISTS idx_audit_log_project;
        DROP TABLE IF EXISTS system_meta;
        ALTER TABLE users DROP COLUMN IF EXISTS role_changed_at;
        ALTER TABLE users DROP COLUMN IF EXISTS granted_by;
        ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
        ALTER TABLE users
            ADD CONSTRAINT users_role_check CHECK (role IN ('super_admin', 'user'));
        """
    )
