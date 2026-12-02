"""Phase 11.2: bot identities, overlap tokens, attribution.

Revision ID: 0005_bots_tokens
Revises: 0004_teams_spaces
Create Date: 2026-11-23

Additive only:

* ``bot_profiles`` — one row per bot (service user): team, responsible human,
  purpose, platform, default project, status (active/quarantined), limits.
* ``user_tokens`` — a pending second token per user for overlap rotation
  (72 h). It is promoted to the primary ``users.token_hash`` on first use.
* ``users.token_last_used_at`` and ``memories.created_via`` (mcp/api/ui/connector).

Rollback: the 2.4 app ignores all of this (a pending second token simply does
not work there; the bot keeps its primary token). Use
``--rollback-stamp 0004_teams_spaces`` or run 2.4 with
``CENTRALBRAIN_ALLOW_SCHEMA_AHEAD=1``. ``downgrade`` refuses while rows exist.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_bots_tokens"
down_revision: str | None = "0004_teams_spaces"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_profiles (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            team_id BIGINT NULL REFERENCES teams(id) ON DELETE SET NULL,
            owner_user_id BIGINT NULL REFERENCES users(id) ON DELETE SET NULL,
            purpose TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT 'grok',
            default_project TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            limits JSONB NOT NULL DEFAULT '{}'::jsonb,
            quarantined_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT bot_profiles_status_check CHECK (status IN ('active', 'quarantined'))
        );
        CREATE INDEX IF NOT EXISTS idx_bot_profiles_owner ON bot_profiles (owner_user_id);

        CREATE TABLE IF NOT EXISTS user_tokens (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NULL,
            revoked_at TIMESTAMPTZ NULL,
            last_used_at TIMESTAMPTZ NULL
        );
        CREATE INDEX IF NOT EXISTS idx_user_tokens_user ON user_tokens (user_id);

        ALTER TABLE users ADD COLUMN IF NOT EXISTS token_last_used_at TIMESTAMPTZ NULL;
        ALTER TABLE memories ADD COLUMN IF NOT EXISTS created_via TEXT NULL;
        ALTER TABLE memories DROP CONSTRAINT IF EXISTS memories_created_via_check;
        ALTER TABLE memories ADD CONSTRAINT memories_created_via_check
            CHECK (created_via IS NULL OR created_via IN ('mcp', 'api', 'ui', 'connector'));
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM bot_profiles)
               OR EXISTS (SELECT 1 FROM user_tokens)
               OR EXISTS (SELECT 1 FROM memories WHERE created_via IS NOT NULL)
            THEN
                RAISE EXCEPTION
                    'Refusing downgrade: bot profiles, second tokens or attributed memories exist; use --rollback-stamp instead';
            END IF;
        END $$;

        ALTER TABLE memories DROP CONSTRAINT IF EXISTS memories_created_via_check;
        ALTER TABLE memories DROP COLUMN IF EXISTS created_via;
        ALTER TABLE users DROP COLUMN IF EXISTS token_last_used_at;
        DROP TABLE IF EXISTS user_tokens;
        DROP TABLE IF EXISTS bot_profiles;
        """
    )
