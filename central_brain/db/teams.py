"""Phase 11.1: teams, team project grants and spaces (projects with a kind).

A user's effective role on a project is the highest of their direct membership
(``user_projects``) and every grant of every team they belong to; bots stay
capped at Editor. Team grants only ever *add* access. They are applied only
when ``CENTRALBRAIN_TEAMS`` is on (default off), so a deploy of this code
changes nobody's access until the owner switches it on.

Spaces are ordinary projects with ``projects.kind``:
``client`` (default), ``shared`` (Studio), ``team`` (team-*), ``private`` (bot-*).
Private spaces use direct memberships only, so they stay private even on an
older app image or with teams switched off.
"""

from __future__ import annotations

import os
import re
from typing import Any

import psycopg

from central_brain.models import SCOPE_RANK, ForbiddenError, User, ValidationError, validate_project

TEAM_KINDS = ("team", "owners", "coordination")
TEAM_ROLES = ("member", "lead")
SPACE_KINDS = ("client", "shared", "team", "private")
SCOPES = ("read", "write", "admin")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_OFF = ("", "0", "false", "no", "off")

# Recommended Wave A layout (decisions 1-3). Grants are (team, space, scope, lead_scope).
DEFAULT_TEAMS: tuple[tuple[str, str, str], ...] = (
    ("owners", "Owners", "owners"),
    ("content", "Content", "team"),
    ("dev", "Dev", "team"),
    ("coordination", "Coordination", "coordination"),
)
DEFAULT_SPACES: tuple[tuple[str, str, str], ...] = (
    ("Studio", "shared", "Company conventions, brand voice and SOPs shared by every team."),
    ("team-content", "team", "Content team working memory."),
    ("team-dev", "team", "Dev team working memory."),
    ("team-coordination", "team", "Father Bot coordination notes."),
)
DEFAULT_GRANTS: tuple[tuple[str, str, str, str | None], ...] = (
    ("owners", "Studio", "admin", None),
    ("content", "Studio", "read", "write"),
    ("dev", "Studio", "read", "write"),
    ("coordination", "Studio", "write", None),
    ("owners", "team-content", "admin", None),
    ("content", "team-content", "write", "admin"),
    ("coordination", "team-content", "read", None),
    ("owners", "team-dev", "admin", None),
    ("dev", "team-dev", "write", "admin"),
    ("coordination", "team-dev", "read", None),
    ("owners", "team-coordination", "admin", None),
    ("coordination", "team-coordination", "write", "admin"),
)
# Father Bot reads the client project too (decision 3), only if it exists.
DEFAULT_CLIENT_READ: tuple[tuple[str, str], ...] = (("coordination", "Acme"),)


def teams_enabled() -> bool:
    return (os.environ.get("CENTRALBRAIN_TEAMS") or "").strip().lower() not in _OFF


def validate_team_slug(slug: str) -> str:
    s = (slug or "").strip().lower()
    if not _SLUG_RE.match(s):
        raise ValidationError("Team slug must be 1-63 chars: a-z, 0-9 and '-'")
    return s


def _scope(value: str | None, *, allow_none: bool = False) -> str | None:
    v = (value or "").strip().lower()
    if not v and allow_none:
        return None
    if v not in SCOPES:
        raise ValidationError(f"Invalid scope '{value}'. Allowed: read, write, admin")
    return v


def private_space_name(username: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (username or "").strip().lower()).strip("-")
    if not base:
        raise ValidationError("Cannot derive a private space name from this username")
    return f"bot-{base}"[:100]


def _max_scope(a: str | None, b: str | None) -> str | None:
    if not a:
        return b
    if not b:
        return a
    return a if SCOPE_RANK.get(a, 0) >= SCOPE_RANK.get(b, 0) else b


class TeamsMixin:
    # --- effective access (used by every ACL path) -----------------------

    def _team_scopes(self, user_id: int, project: str | None = None) -> dict[str, str]:
        if not teams_enabled():
            return {}
        sql = """
            SELECT tp.project,
                   CASE WHEN tm.team_role = 'lead' THEN COALESCE(tp.lead_scope, tp.scope)
                        ELSE tp.scope END AS scope
              FROM team_members tm
              JOIN team_projects tp ON tp.team_id = tm.team_id
             WHERE tm.user_id = %s
        """
        params: list[Any] = [user_id]
        if project is not None:
            sql += " AND tp.project = %s"
            params.append(project)
        try:
            with self.connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except psycopg.errors.UndefinedTable:
            return {}
        out: dict[str, str] = {}
        for r in rows:
            out[r["project"]] = _max_scope(out.get(r["project"]), r["scope"]) or "read"
        return out

    def effective_project_scopes(self, user: User) -> dict[str, str]:
        """project -> effective scope (direct ∪ team, max; bots capped at Editor)."""
        from central_brain.rbac import effective_project_scope

        merged: dict[str, str] = {}
        for project, granted in self.user_project_scopes(user.id).items():
            merged[project] = (granted or "admin").strip().lower() or "admin"
        for project, granted in self._team_scopes(user.id).items():
            merged[project] = _max_scope(merged.get(project), granted) or "read"
        out: dict[str, str] = {}
        for project, granted in merged.items():
            eff = effective_project_scope(user, granted)
            if eff:
                out[project] = eff
        return out

    def accessible_project_names(self, user: User) -> list[str]:
        """Projects a non-super user may read (direct or via a team)."""
        direct = self.list_user_projects(user.id)
        extra = [p for p in self._team_scopes(user.id) if p not in direct]
        return sorted(set(direct) | set(extra), key=str.lower)

    def team_project_scope(self, user: User, project: str) -> str | None:
        return self._team_scopes(user.id, project).get(project)

    # --- teams -----------------------------------------------------------

    def _team_row(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        at = d.get("created_at")
        d["created_at"] = at.isoformat() if hasattr(at, "isoformat") else str(at or "")
        return d

    def create_team(
        self,
        slug: str,
        name: str = "",
        *,
        kind: str = "team",
        description: str = "",
        actor: User | None = None,
    ) -> dict[str, Any]:
        slug = validate_team_slug(slug)
        kind = (kind or "team").strip().lower()
        if kind not in TEAM_KINDS:
            raise ValidationError(f"Invalid team kind '{kind}'")
        name = (name or slug).strip()[:120] or slug
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO teams (slug, name, kind, description) VALUES (%s, %s, %s, %s)
                ON CONFLICT (slug) DO NOTHING RETURNING *
                """,
                (slug, name, kind, (description or "")[:500]),
            ).fetchone()
            conn.commit()
        if row is None:
            raise ValueError(f"Team '{slug}' already exists")
        self.write_audit(action="team.create", user=actor, target_type="team", target_id=slug,
                         detail={"kind": kind})
        return self._team_row(row)

    def get_team(self, slug: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM teams WHERE slug = %s", ((slug or "").strip().lower(),)).fetchone()
        return self._team_row(row) if row else None

    def list_teams(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*,
                       (SELECT COUNT(*) FROM team_members m WHERE m.team_id = t.id) AS member_count,
                       (SELECT COUNT(*) FROM team_projects p WHERE p.team_id = t.id) AS grant_count
                  FROM teams t ORDER BY t.slug
                """
            ).fetchall()
        return [self._team_row(r) for r in rows]

    def delete_team(self, slug: str, *, actor: User | None = None) -> bool:
        team = self.get_team(slug)
        if team is None:
            return False
        with self.connect() as conn:
            conn.execute("DELETE FROM teams WHERE id = %s", (team["id"],))
            conn.commit()
        self.write_audit(action="team.delete", user=actor, target_type="team", target_id=team["slug"])
        return True

    def _require_team(self, slug: str) -> dict[str, Any]:
        team = self.get_team(slug)
        if team is None:
            raise KeyError(f"Team '{slug}' not found")
        return team

    def list_team_members(self, slug: str) -> list[dict[str, Any]]:
        team = self._require_team(slug)
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.username, u.display_name, u.role, u.status, tm.team_role
                  FROM team_members tm JOIN users u ON u.id = tm.user_id
                 WHERE tm.team_id = %s ORDER BY tm.team_role DESC, LOWER(u.username)
                """,
                (team["id"],),
            ).fetchall()
        return [dict(r) for r in rows]

    def user_teams(self, user_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.id, t.slug, t.name, t.kind, tm.team_role
                  FROM team_members tm JOIN teams t ON t.id = tm.team_id
                 WHERE tm.user_id = %s ORDER BY t.slug
                """,
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def is_team_lead(self, user: User, slug: str) -> bool:
        return any(t["slug"] == slug and t["team_role"] == "lead" for t in self.user_teams(user.id))

    def can_manage_team_members(self, actor: User, slug: str) -> bool:
        return actor.is_org_admin or (not actor.is_service and self.is_team_lead(actor, slug))

    def add_team_member(
        self, slug: str, user_id: int, team_role: str = "member", *, actor: User | None = None
    ) -> None:
        team = self._require_team(slug)
        team_role = (team_role or "member").strip().lower()
        if team_role not in TEAM_ROLES:
            raise ValidationError("team_role must be member or lead")
        target = self.get_user_by_id(user_id)
        if target is None:
            raise KeyError(f"User {user_id} not found")
        if actor is not None:
            if not self.can_manage_team_members(actor, team["slug"]):
                raise ForbiddenError("Forbidden: only org admins or this team's lead manage members")
            if team_role == "lead" and not actor.is_org_admin:
                raise ForbiddenError("Forbidden: only org admins appoint team leads")
        if target.is_service and team_role == "lead":
            raise ValidationError("Bots cannot be team leads")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO team_members (team_id, user_id, team_role) VALUES (%s, %s, %s)
                ON CONFLICT (team_id, user_id) DO UPDATE SET team_role = EXCLUDED.team_role
                """,
                (team["id"], user_id, team_role),
            )
            conn.commit()
        self.write_audit(action="team.member.set", user=actor, target_type="user",
                         target_id=str(user_id), detail={"team": team["slug"], "team_role": team_role})

    def remove_team_member(self, slug: str, user_id: int, *, actor: User | None = None) -> None:
        team = self._require_team(slug)
        if actor is not None and not self.can_manage_team_members(actor, team["slug"]):
            raise ForbiddenError("Forbidden: only org admins or this team's lead manage members")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT team_role FROM team_members WHERE team_id = %s AND user_id = %s",
                (team["id"], user_id),
            ).fetchone()
            if row and row["team_role"] == "lead" and actor is not None and not actor.is_org_admin:
                raise ForbiddenError("Forbidden: only org admins remove a team lead")
            conn.execute("DELETE FROM team_members WHERE team_id = %s AND user_id = %s", (team["id"], user_id))
            conn.commit()
        self.write_audit(action="team.member.remove", user=actor, target_type="user",
                         target_id=str(user_id), detail={"team": team["slug"]})

    def list_team_grants(self, slug: str | None = None, project: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if slug:
            clauses.append("t.slug = %s")
            params.append(slug.strip().lower())
        if project:
            clauses.append("tp.project = %s")
            params.append(project)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT t.slug AS team, tp.project, tp.scope, tp.lead_scope
                  FROM team_projects tp JOIN teams t ON t.id = tp.team_id
                  {where} ORDER BY t.slug, LOWER(tp.project)
                """,  # noqa: S608 - fixed clause strings, values are parameters
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def set_team_grant(
        self,
        slug: str,
        project: str,
        scope: str,
        lead_scope: str | None = None,
        *,
        actor: User | None = None,
        overwrite: bool = True,
    ) -> None:
        team = self._require_team(slug)
        project = validate_project(project)
        scope_v = _scope(scope)
        lead_v = _scope(lead_scope, allow_none=True)
        space = self.get_project_by_name(project)
        if space is not None and space.kind == "private":
            raise ValidationError("Private spaces cannot be granted to a team")
        self.ensure_project(project)
        conflict = "DO UPDATE SET scope = EXCLUDED.scope, lead_scope = EXCLUDED.lead_scope" if overwrite else "DO NOTHING"
        with self.connect() as conn:
            conn.execute(
                f"""
                INSERT INTO team_projects (team_id, project, scope, lead_scope) VALUES (%s, %s, %s, %s)
                ON CONFLICT (team_id, project) {conflict}
                """,  # noqa: S608 - conflict clause is one of two fixed strings
                (team["id"], project, scope_v, lead_v),
            )
            conn.commit()
        self.write_audit(action="team.grant.set", user=actor, project=project, target_type="team",
                         target_id=team["slug"], detail={"scope": scope_v, "lead_scope": lead_v})

    def remove_team_grant(self, slug: str, project: str, *, actor: User | None = None) -> None:
        team = self._require_team(slug)
        with self.connect() as conn:
            conn.execute("DELETE FROM team_projects WHERE team_id = %s AND project = %s", (team["id"], project))
            conn.commit()
        self.write_audit(action="team.grant.remove", user=actor, project=project, target_type="team",
                         target_id=team["slug"])

    # --- spaces ----------------------------------------------------------

    def set_project_kind(
        self, project: str, kind: str, *, owner_user_id: int | None = None, actor: User | None = None
    ) -> None:
        project = validate_project(project)
        kind = (kind or "").strip().lower()
        if kind not in SPACE_KINDS:
            raise ValidationError(f"Invalid space kind '{kind}'")
        self.ensure_project(project)
        with self.connect() as conn:
            if kind == "private":
                granted = conn.execute(
                    "SELECT 1 FROM team_projects WHERE project = %s LIMIT 1", (project,)
                ).fetchone()
                if granted:
                    raise ValidationError("Remove team grants before making a space private")
            conn.execute(
                "UPDATE projects SET kind = %s, owner_user_id = COALESCE(%s, owner_user_id) WHERE name = %s",
                (kind, owner_user_id, project),
            )
            conn.commit()
        self.write_audit(action="space.kind.set", user=actor, project=project, target_type="project",
                         target_id=project, detail={"kind": kind, "owner_user_id": owner_user_id})

    def ensure_private_space(self, bot_user_id: int, owner_user_id: int, *, actor: User | None = None) -> str:
        """``bot-<username>``: bot Editor, its responsible human Project admin, nobody else."""
        bot = self.get_user_by_id(bot_user_id)
        owner = self.get_user_by_id(owner_user_id)
        if bot is None or owner is None:
            raise KeyError("User not found")
        if not bot.is_service:
            raise ValidationError("Private bot spaces are for service (bot) users")
        if owner.is_service:
            raise ValidationError("The responsible person must be a human user")
        name = private_space_name(bot.username)
        existing = self.get_project_by_name(name)
        if existing is not None and existing.kind != "private" and existing.kind != "client":
            raise ValidationError(f"'{name}' exists and is not a private space")
        self.set_project_kind(name, "private", owner_user_id=owner.id, actor=actor)
        self.assign_project(bot.id, name, "write", actor=actor)
        self.assign_project(owner.id, name, "admin", actor=actor)
        return name

    def seed_default_spaces(self, *, actor: User | None = None, client_project: str = "Acme") -> dict[str, Any]:
        """Create the recommended teams, spaces and grants. Idempotent; never overwrites edits."""
        created = {"teams": [], "spaces": [], "grants": 0}
        for slug, name, kind in DEFAULT_TEAMS:
            if self.get_team(slug) is None:
                self.create_team(slug, name, kind=kind, actor=actor)
                created["teams"].append(slug)
        for space, kind, desc in DEFAULT_SPACES:
            existing = self.get_project_by_name(space)
            if existing is None:
                self.create_project(space, description=desc)
                created["spaces"].append(space)
                self.set_project_kind(space, kind, actor=actor)
            elif existing.kind == "client" and not self.list_team_grants(project=space):
                self.set_project_kind(space, kind, actor=actor)
        before = len(self.list_team_grants())
        for team, space, scope, lead in DEFAULT_GRANTS:
            self.set_team_grant(team, space, scope, lead, actor=actor, overwrite=False)
        for team, space in DEFAULT_CLIENT_READ:
            if client_project and space == "Acme" and self.get_project_by_name(client_project) is not None:
                self.set_team_grant(team, client_project, "read", None, actor=actor, overwrite=False)
        created["grants"] = len(self.list_team_grants()) - before
        return created

    def promote_memory(self, memory_id: int, target_project: str, *, user: User) -> Any:
        """Copy a memory into another space (Editor on the target; source stays).

        Cross-project links are not allowed, so provenance is an evidence item
        pointing at the source memory.
        """
        target_project = validate_project(target_project)
        src = self.get(int(memory_id))
        if src is None:
            raise KeyError(f"Memory {memory_id} not found")
        if self.project_scope(user, src.project) is None:
            raise KeyError(f"Memory {memory_id} not found")  # do not reveal other spaces
        if src.project == target_project:
            raise ValidationError("Memory is already in that space")
        if src.status != "active":
            raise ValidationError("Only active memories can be promoted")
        self.require_project_access(user, target_project, "write")
        evidence = [
            {"kind": e.get("kind"), "ref": e.get("ref", ""), "excerpt": e.get("excerpt", "")}
            for e in (src.evidence or [])[:19]
            if isinstance(e, dict)
        ]
        evidence.append({
            "kind": "generated_analysis" if user.is_service else "human_decision",
            "ref": f"centralbrain://memory/{src.id}?project={src.project}",
            "excerpt": f"Promoted from {src.project} (memory {src.id}) by {user.username}",
        })
        if self.bot_must_draft(user, target_project):
            # Phase 11.2: a bot promoting into a client/shared space makes a draft.
            draft = self.create_memory_draft(
                project=target_project, category=src.category, content=src.content,
                importance=src.importance, source="ai_inferred",
                candidate_reason=f"promoted from {src.project}#{src.id}", action="SAVE",
                decision_reason="bot promotion into a reviewed space", confidence=None,
                existing_memory_id=None, related_json="[]", llm_model=None, user_id=user.id,
            )
            self.write_audit(action="memory.promote.draft", user=user, project=target_project,
                             target_type="draft", target_id=str(draft.id),
                             detail={"from_project": src.project, "from_id": src.id})
            return draft
        new = self.save(
            project=target_project,
            category=src.category,
            content=src.content,
            importance=src.importance,
            source="ai_inferred" if user.is_service else src.source,
            user=user,
            evidence=evidence,
            reason=f"promoted from {src.project}#{src.id}",
        )
        self.write_audit(action="memory.promote", user=user, project=target_project,
                         target_type="memory", target_id=str(new.id),
                         detail={"from_project": src.project, "from_id": src.id})
        return new
