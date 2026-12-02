"""Phase 11.1: teams, team grants and space kinds.

Revision ID: 0004_teams_spaces
Revises: 0003_rbac_bootstrap
Create Date: 2026-11-23

Additive only. New tables ``teams``, ``team_members`` and ``team_projects``;
two new columns on ``projects``: ``kind`` (client/shared/team/private, default
``client`` so every existing project keeps its meaning) and a nullable
``owner_user_id``. No existing row is rewritten except the ``kind`` default.
Team grants only ever *add* access and are applied by the app only when
``CENTRALBRAIN_TEAMS`` is on. Do not run against host port 5432.

Rollback: an older app (2.3 / 2.2) ignores these tables and columns. Because
the older app refuses to start on an unknown revision, roll back with
``python -m central_brain.db.migrate --rollback-stamp 0003_rbac_bootstrap``
(keeps all data, only moves the version marker). ``downgrade`` really drops the
objects and refuses while any team, membership, grant or non-client space exists.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_teams_spaces"
down_revision: str | None = "0003_rbac_bootstrap"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS teams (
            id BIGSERIAL PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'team',
            description TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT teams_slug_check CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
            CONSTRAINT teams_kind_check CHECK (kind IN ('team', 'owners', 'coordination'))
        );

        CREATE TABLE IF NOT EXISTS team_members (
            team_id BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            team_role TEXT NOT NULL DEFAULT 'member',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (team_id, user_id),
            CONSTRAINT team_members_role_check CHECK (team_role IN ('member', 'lead'))
        );
        CREATE INDEX IF NOT EXISTS idx_team_members_user ON team_members (user_id);

        CREATE TABLE IF NOT EXISTS team_projects (
            team_id BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            project TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'read',
            lead_scope TEXT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (team_id, project),
            CONSTRAINT team_projects_scope_check CHECK (scope IN ('read', 'write', 'admin')),
            CONSTRAINT team_projects_lead_scope_check
                CHECK (lead_scope IS NULL OR lead_scope IN ('read', 'write', 'admin'))
        );
        CREATE INDEX IF NOT EXISTS idx_team_projects_project ON team_projects (project);

        ALTER TABLE projects ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'client';
        ALTER TABLE projects ADD COLUMN IF NOT EXISTS owner_user_id BIGINT NULL
            REFERENCES users(id) ON DELETE SET NULL;
        ALTER TABLE projects DROP CONSTRAINT IF EXISTS projects_kind_check;
        ALTER TABLE projects ADD CONSTRAINT projects_kind_check
            CHECK (kind IN ('client', 'shared', 'team', 'private'));
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM teams)
               OR EXISTS (SELECT 1 FROM team_members)
               OR EXISTS (SELECT 1 FROM team_projects)
               OR EXISTS (SELECT 1 FROM projects WHERE kind <> 'client' OR owner_user_id IS NOT NULL)
            THEN
                RAISE EXCEPTION
                    'Refusing downgrade: teams, grants or non-client spaces exist; use --rollback-stamp instead';
            END IF;
        END $$;

        ALTER TABLE projects DROP CONSTRAINT IF EXISTS projects_kind_check;
        ALTER TABLE projects DROP COLUMN IF EXISTS owner_user_id;
        ALTER TABLE projects DROP COLUMN IF EXISTS kind;
        DROP TABLE IF EXISTS team_projects;
        DROP TABLE IF EXISTS team_members;
        DROP TABLE IF EXISTS teams;
        """
    )
