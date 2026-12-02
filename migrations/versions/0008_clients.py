"""Phase 11.6: client records (one per client space, Acme first).

Revision ID: 0008_clients
Revises: 0007_governance
Create Date: 2026-11-23

Additive only: ``client_records`` keyed by space name. Facts about the client's work
stay as memories; this row holds the account fields a person maintains.

Rollback: older apps ignore the table. Use ``--rollback-stamp 0007_governance``.
``downgrade`` refuses while rows exist.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008_clients"
down_revision: str | None = "0007_governance"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS client_records (
          project TEXT PRIMARY KEY,
          display_name TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('prospect', 'active', 'paused', 'former')),
          industry TEXT NOT NULL DEFAULT '',
          services TEXT NOT NULL DEFAULT '',
          account_owner_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
          start_date TEXT NOT NULL DEFAULT '',
          renewal_date TEXT NOT NULL DEFAULT '',
          notes TEXT NOT NULL DEFAULT '',
          tags JSONB NOT NULL DEFAULT '[]'::jsonb,
          updated_by BIGINT REFERENCES users(id) ON DELETE SET NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM client_records) THEN
                RAISE EXCEPTION 'Refusing downgrade of 0008_clients: rows exist. '
                                'Use --rollback-stamp 0007_governance to keep data.';
            END IF;
        END $$;
        DROP TABLE IF EXISTS client_records;
        """
    )
