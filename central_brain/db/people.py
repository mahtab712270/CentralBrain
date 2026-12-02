"""People directory (Wave B 4.0.0): records, teams, projects, and expertise."""

from __future__ import annotations

from typing import Any

from psycopg.errors import UndefinedTable, UniqueViolation

from central_brain.db.util import utc_now
from central_brain.models import (
    ForbiddenError,
    User,
    ValidationError,
    validate_display_name,
    validate_email,
    validate_notes,
    validate_project,
    validate_username,
)

STATUSES = ("active", "former")
RELATIONSHIPS = ("member", "lead", "account", "expert")
TEAM_ROLES = ("member", "lead")
EXPERTISE_SOURCES = ("manual", "memory", "code")
_LIST_CAP = 200


def _iso(value: Any) -> str:
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PeopleMixin:
    def backfill_people_from_users(self) -> int:
        """Insert missing people rows for non-service users. Returns rows inserted."""
        sql = """
            INSERT INTO people (user_id, display_name, role_title, status, email, notes)
            SELECT u.id,
                   CASE WHEN COALESCE(u.display_name, '') <> '' THEN u.display_name
                        ELSE u.username END,
                   '',
                   CASE WHEN u.status = 'disabled' THEN 'former' ELSE 'active' END,
                   COALESCE(u.email, ''),
                   COALESCE(u.notes, '')
              FROM users u
             WHERE u.role IS DISTINCT FROM 'service'
               AND NOT EXISTS (SELECT 1 FROM people p WHERE p.user_id = u.id)
            """
        try:
            with self.connect() as conn:  # type: ignore[attr-defined]
                cur = conn.execute(sql)
                n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.commit()
                return int(n)
        except UndefinedTable:
            return 0

    def ensure_person_for_user(
        self, user: User, *, actor: User | None = None
    ) -> dict[str, Any] | None:
        """Create a directory row for a human login if one is not already linked."""
        if user.is_service:
            return None
        try:
            with self.connect() as conn:  # type: ignore[attr-defined]
                existing = conn.execute(
                    "SELECT id FROM people WHERE user_id = %s", (user.id,)
                ).fetchone()
                if existing:
                    return self.get_person(int(existing["id"]), user=actor or user)
                name = (user.display_name or "").strip() or user.username
                row = conn.execute(
                    """
                    INSERT INTO people (user_id, display_name, role_title, status, email, notes)
                    VALUES (%s, %s, '', 'active', %s, %s)
                    RETURNING id
                    """,
                    (user.id, name[:120], user.email or "", user.notes or ""),
                ).fetchone()
                conn.commit()
            assert row is not None
            return self.get_person(int(row["id"]), user=actor or user)
        except UndefinedTable:
            return None
        except UniqueViolation:
            with self.connect() as conn:  # type: ignore[attr-defined]
                row = conn.execute(
                    "SELECT id FROM people WHERE user_id = %s", (user.id,)
                ).fetchone()
            if row:
                return self.get_person(int(row["id"]), user=actor or user)
            return None

    def can_edit_people(
        self,
        user: User,
        *,
        project: str | None = None,
        person: dict[str, Any] | None = None,
    ) -> bool:
        """Org admins, or a space admin of a relevant project, may write. Services may not."""
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        scopes = self.effective_project_scopes(user)  # type: ignore[attr-defined]
        admin_spaces = {p for p, s in scopes.items() if s == "admin"}
        if not admin_spaces:
            return False
        if project and project in admin_spaces:
            return True
        if person:
            owned = {str(p["project"]) for p in person.get("projects") or []}
            if owned & admin_spaces:
                return True
        return False

    def _viewer_spaces(self, user: User, conn: Any | None = None) -> list[str]:
        if user.is_org_admin:
            if conn is None:
                with self.connect() as owned:  # type: ignore[attr-defined]
                    rows = owned.execute(
                        "SELECT name FROM projects ORDER BY LOWER(name)"
                    ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT name FROM projects ORDER BY LOWER(name)"
                ).fetchall()
            return [str(r["name"]) for r in rows]
        return list(self.accessible_project_names(user))  # type: ignore[attr-defined]

    def _viewer_team_ids(self, user: User) -> list[int]:
        rows = self.user_teams(user.id)  # type: ignore[attr-defined]
        return [int(r["id"]) for r in rows]

    def _visible_clause(
        self, user: User
    ) -> tuple[str, list[Any]]:
        if user.is_org_admin:
            return "TRUE", []
        spaces = self._viewer_spaces(user)
        team_ids = self._viewer_team_ids(user)
        parts = ["p.user_id = %s"]
        params: list[Any] = [user.id]
        if spaces:
            parts.append(
                "EXISTS (SELECT 1 FROM people_projects pp "
                "WHERE pp.person_id = p.id AND pp.project = ANY(%s))"
            )
            params.append(spaces)
            parts.append(
                "p.user_id IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM user_projects up "
                "WHERE up.user_id = p.user_id AND up.project = ANY(%s))"
            )
            params.append(spaces)
        if team_ids:
            parts.append(
                "EXISTS (SELECT 1 FROM people_teams pt "
                "WHERE pt.person_id = p.id AND pt.team_id = ANY(%s))"
            )
            params.append(team_ids)
            parts.append(
                "p.user_id IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM team_members tm "
                "WHERE tm.user_id = p.user_id AND tm.team_id = ANY(%s))"
            )
            params.append(team_ids)
        return "(" + " OR ".join(parts) + ")", params

    def _person_is_visible(self, conn: Any, person_id: int, user: User) -> bool:
        where, params = self._visible_clause(user)
        row = conn.execute(
            f"SELECT 1 FROM people p WHERE p.id = %s AND {where}",
            [person_id, *params],
        ).fetchone()
        return row is not None

    def _attach(self, conn: Any, person: dict[str, Any], user: User) -> dict[str, Any]:
        pid = int(person["id"])
        teams = conn.execute(
            """
            SELECT pt.team_id, t.slug AS team_slug, t.name AS team_name, pt.team_role
              FROM people_teams pt
              JOIN teams t ON t.id = pt.team_id
             WHERE pt.person_id = %s
             ORDER BY t.slug
            """,
            (pid,),
        ).fetchall()
        projects = conn.execute(
            """
            SELECT project, relationship
              FROM people_projects
             WHERE person_id = %s
             ORDER BY project
            """,
            (pid,),
        ).fetchall()
        manual = conn.execute(
            """
            SELECT topic, source, project, evidence_ref
              FROM people_expertise
             WHERE person_id = %s
             ORDER BY LOWER(topic), project
            """,
            (pid,),
        ).fetchall()
        spaces = self._viewer_spaces(user, conn)
        derived = self._derived_expertise(conn, person, spaces)
        username = ""
        if person.get("user_id"):
            urow = conn.execute(
                "SELECT username FROM users WHERE id = %s",
                (person["user_id"],),
            ).fetchone()
            if urow:
                username = str(urow["username"])
        out = {
            "id": pid,
            "user_id": int(person["user_id"]) if person.get("user_id") else None,
            "username": username,
            "display_name": person["display_name"],
            "role_title": person.get("role_title") or "",
            "status": person.get("status") or "active",
            "email": person.get("email") or "",
            "notes": person.get("notes") or "",
            "created_at": _iso(person.get("created_at")),
            "updated_at": _iso(person.get("updated_at")),
            "teams": [dict(r) for r in teams],
            "projects": [dict(r) for r in projects],
            "expertise": [dict(r) for r in manual] + derived,
        }
        out["can_edit"] = self.can_edit_people(user, person=out)
        return out

    def _derived_expertise(
        self, conn: Any, person: dict[str, Any], spaces: list[str]
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        uid = person.get("user_id")
        if not uid or not spaces:
            return out
        rows = conn.execute(
            """
            SELECT category, project, COUNT(*) AS n, MIN(id) AS evidence_ref
              FROM memories
             WHERE author_user_id = %s AND status = 'active'
               AND project = ANY(%s)
             GROUP BY category, project
             ORDER BY n DESC
             LIMIT 10
            """,
            (uid, spaces),
        ).fetchall()
        for r in rows:
            topic = str(r["category"]).replace("_", " ")
            out.append(
                {
                    "topic": topic,
                    "source": "memory",
                    "project": r["project"],
                    "evidence_ref": f"memory:{r['evidence_ref']}",
                }
            )
        try:
            rows = conn.execute(
                """
                SELECT e.kind, e.name, e.qualified_name, e.project, e.id, COUNT(*) AS n
                  FROM memory_code_refs r
                  JOIN memories m ON m.id = r.memory_id
                  JOIN code_entities e ON e.id = r.entity_id
                 WHERE m.author_user_id = %s AND m.status = 'active'
                   AND e.project = ANY(%s) AND e.removed_at IS NULL
                   AND r.stale IS NOT TRUE
                 GROUP BY e.kind, e.name, e.qualified_name, e.project, e.id
                 ORDER BY n DESC
                 LIMIT 8
                """,
                (uid, spaces),
            ).fetchall()
        except UndefinedTable:
            rows = []
        for r in rows:
            out.append(
                {
                    "topic": r["qualified_name"] or r["name"],
                    "source": "code",
                    "project": r["project"],
                    "evidence_ref": f"C-{r['id']}",
                }
            )
        return out

    def list_people(
        self,
        user: User,
        *,
        q: str = "",
        team: str = "",
        project: str = "",
        status: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        self.backfill_people_from_users()
        limit = max(1, min(int(limit or 100), _LIST_CAP))
        where, params = self._visible_clause(user)
        extra: list[str] = []
        q = (q or "").strip()
        if q:
            like = "%" + _like_escape(q) + "%"
            extra.append(
                "(p.display_name ILIKE %s ESCAPE '\\' OR p.role_title ILIKE %s ESCAPE '\\' "
                "OR p.email ILIKE %s ESCAPE '\\' OR p.notes ILIKE %s ESCAPE '\\')"
            )
            params.extend([like, like, like, like])
        if status:
            if status not in STATUSES:
                raise ValidationError("status must be active or former")
            extra.append("p.status = %s")
            params.append(status)
        if project:
            project = validate_project(project)
            extra.append(
                "EXISTS (SELECT 1 FROM people_projects pp "
                "WHERE pp.person_id = p.id AND pp.project = %s)"
            )
            params.append(project)
        if team:
            slug = (team or "").strip().lower()
            extra.append(
                "EXISTS (SELECT 1 FROM people_teams pt JOIN teams t ON t.id = pt.team_id "
                "WHERE pt.person_id = p.id AND t.slug = %s)"
            )
            params.append(slug)
        clause = where if not extra else where + " AND " + " AND ".join(extra)
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT p.* FROM people p
                 WHERE {clause}
                 ORDER BY LOWER(p.display_name), p.id
                 LIMIT %s
                """,
                [*params, limit],
            ).fetchall()
            return [self._attach(conn, dict(r), user) for r in rows]

    def get_person(self, person_id: int, *, user: User) -> dict[str, Any]:
        self.backfill_people_from_users()
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM people WHERE id = %s", (int(person_id),)
            ).fetchone()
            if row is None or not self._person_is_visible(conn, int(person_id), user):
                raise KeyError(f"Person {person_id} not found")
            return self._attach(conn, dict(row), user)

    def _require_can_edit(
        self,
        actor: User,
        *,
        person: dict[str, Any] | None = None,
        projects: list[dict[str, Any]] | None = None,
    ) -> None:
        if actor.is_service:
            raise ForbiddenError("Service accounts cannot edit the people directory")
        if actor.is_org_admin:
            return
        scopes = self.effective_project_scopes(actor)  # type: ignore[attr-defined]
        admin_spaces = {p for p, s in scopes.items() if s == "admin"}
        if person and self.can_edit_people(actor, person=person):
            if projects:
                for item in projects:
                    proj = validate_project(item["project"])
                    if proj not in admin_spaces and not any(
                        str(p["project"]) == proj for p in person.get("projects") or []
                    ):
                        if proj not in admin_spaces:
                            raise ForbiddenError(
                                f"Forbidden: you are not an admin of {proj}"
                            )
            return
        if projects:
            names = [validate_project(p["project"]) for p in projects]
            if names and all(n in admin_spaces for n in names):
                return
        if self.can_edit_people(actor, person=person):
            return
        raise ForbiddenError(
            "Forbidden: only org admins or a space admin can edit people"
        )

    def _parse_projects(self, projects: Any) -> list[dict[str, str]]:
        if projects is None:
            return []
        if isinstance(projects, str):
            items: list[dict[str, str]] = []
            for part in projects.split(","):
                part = part.strip()
                if not part:
                    continue
                if ":" in part:
                    name, rel = part.split(":", 1)
                else:
                    name, rel = part, "member"
                items.append({"project": name.strip(), "relationship": rel.strip() or "member"})
            projects = items
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in projects:
            if not isinstance(item, dict):
                raise ValidationError("each project must be an object")
            name = validate_project(str(item.get("project") or ""))
            rel = (str(item.get("relationship") or "member")).strip().lower() or "member"
            if rel not in RELATIONSHIPS:
                raise ValidationError(
                    "relationship must be member, lead, account, or expert"
                )
            if name in seen:
                continue
            seen.add(name)
            out.append({"project": name, "relationship": rel})
        return out

    def _parse_teams(self, teams: Any) -> list[dict[str, Any]]:
        if teams is None:
            return []
        if isinstance(teams, str):
            items: list[dict[str, Any]] = []
            for part in teams.split(","):
                part = part.strip()
                if not part:
                    continue
                if ":" in part:
                    slug, role = part.split(":", 1)
                else:
                    slug, role = part, "member"
                items.append({"slug": slug.strip(), "team_role": role.strip() or "member"})
            teams = items
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in teams:
            if not isinstance(item, dict):
                raise ValidationError("each team must be an object")
            slug = (str(item.get("slug") or item.get("team_slug") or "")).strip().lower()
            if not slug:
                raise ValidationError("team slug is required")
            role = (str(item.get("team_role") or "member")).strip().lower() or "member"
            if role not in TEAM_ROLES:
                raise ValidationError("team_role must be member or lead")
            if slug in seen:
                continue
            seen.add(slug)
            team = self.get_team(slug)  # type: ignore[attr-defined]
            if team is None:
                raise ValidationError(f"Team '{slug}' not found")
            out.append({"team_id": int(team["id"]), "slug": slug, "team_role": role})
        return out

    def _parse_expertise(self, expertise: Any) -> list[dict[str, str]]:
        if expertise is None:
            return []
        if isinstance(expertise, str):
            items: list[dict[str, str]] = []
            for part in expertise.split(","):
                part = part.strip()
                if not part:
                    continue
                if "@" in part:
                    topic, proj = part.rsplit("@", 1)
                else:
                    topic, proj = part, ""
                items.append({"topic": topic.strip(), "project": proj.strip()})
            expertise = items
        out: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in expertise:
            if not isinstance(item, dict):
                raise ValidationError("each expertise row must be an object")
            topic = validate_notes(str(item.get("topic") or ""))[:200]
            if not topic:
                raise ValidationError("expertise topic is required")
            proj = str(item.get("project") or "").strip()
            if proj:
                proj = validate_project(proj)
            key = (topic.lower(), proj)
            if key in seen:
                continue
            seen.add(key)
            out.append({"topic": topic, "project": proj, "source": "manual", "evidence_ref": ""})
        return out

    def _resolve_link_username(self, actor: User, username: str) -> int | None:
        username = (username or "").strip()
        if not username:
            return None
        if not actor.is_org_admin:
            raise ForbiddenError("Only org admins can link a person to a login")
        username = validate_username(username)
        found = self.get_user_by_username(username)  # type: ignore[attr-defined]
        if found is None:
            raise ValidationError(f"User '{username}' not found")
        if found.is_service:
            raise ValidationError("Service accounts cannot be linked to a person")
        return int(found.id)

    def save_person(
        self,
        actor: User,
        *,
        person_id: int | None = None,
        display_name: str = "",
        role_title: str = "",
        status: str = "active",
        email: str = "",
        notes: str = "",
        username: str | None = None,
        projects: Any = None,
        teams: Any = None,
        expertise: Any = None,
        replace_links: bool = True,
    ) -> dict[str, Any]:
        existing: dict[str, Any] | None = None
        if person_id is not None:
            # Load without visibility so a space admin of an existing person can edit
            # even if filters would hide them from a typo'd URL — still check visibility.
            try:
                existing = self.get_person(int(person_id), user=actor)
            except KeyError:
                raise KeyError(f"Person {person_id} not found") from None

        parsed_projects = self._parse_projects(projects) if projects is not None else None
        parsed_teams = self._parse_teams(teams) if teams is not None else None
        parsed_expertise = self._parse_expertise(expertise) if expertise is not None else None

        self._require_can_edit(
            actor,
            person=existing,
            projects=parsed_projects if parsed_projects is not None else (
                existing.get("projects") if existing else None
            ),
        )
        if parsed_projects:
            scopes = self.effective_project_scopes(actor)  # type: ignore[attr-defined]
            admin_spaces = {p for p, s in scopes.items() if s == "admin"}
            if not actor.is_org_admin:
                for item in parsed_projects:
                    if item["project"] not in admin_spaces:
                        raise ForbiddenError(
                            f"Forbidden: you are not an admin of {item['project']}"
                        )
            with self.connect() as conn:  # type: ignore[attr-defined]
                for item in parsed_projects:
                    row = conn.execute(
                        "SELECT 1 FROM projects WHERE name = %s", (item["project"],)
                    ).fetchone()
                    if row is None:
                        raise ValidationError(f"Project '{item['project']}' not found")

        display_name = validate_display_name(display_name)
        if not display_name:
            raise ValidationError("display_name is required")
        role_title = validate_display_name(role_title)
        email = validate_email(email)
        notes = validate_notes(notes)
        status = (status or "active").strip().lower() or "active"
        if status not in STATUSES:
            raise ValidationError("status must be active or former")

        link_id: int | None | object = None  # None = leave, int = set, False = clear
        if username is not None:
            uname = username.strip()
            if uname == "":
                if not actor.is_org_admin:
                    raise ForbiddenError("Only org admins can unlink a login")
                link_id = False
            else:
                link_id = self._resolve_link_username(actor, uname)
        elif not existing:
            link_id = None

        now = utc_now()
        with self.connect() as conn:  # type: ignore[attr-defined]
            try:
                if existing:
                    fields = [
                        "display_name = %s",
                        "role_title = %s",
                        "status = %s",
                        "email = %s",
                        "notes = %s",
                        "updated_at = %s",
                    ]
                    args: list[Any] = [
                        display_name,
                        role_title,
                        status,
                        email,
                        notes,
                        now,
                    ]
                    if link_id is False:
                        fields.append("user_id = NULL")
                    elif isinstance(link_id, int):
                        fields.append("user_id = %s")
                        args.append(link_id)
                    args.append(int(existing["id"]))
                    conn.execute(
                        f"UPDATE people SET {', '.join(fields)} WHERE id = %s",
                        args,
                    )
                    pid = int(existing["id"])
                else:
                    uid = link_id if isinstance(link_id, int) else None
                    row = conn.execute(
                        """
                        INSERT INTO people (
                          user_id, display_name, role_title, status, email, notes,
                          created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (uid, display_name, role_title, status, email, notes, now, now),
                    ).fetchone()
                    assert row is not None
                    pid = int(row["id"])

                if replace_links and parsed_projects is not None:
                    conn.execute(
                        "DELETE FROM people_projects WHERE person_id = %s", (pid,)
                    )
                    for item in parsed_projects:
                        conn.execute(
                            """
                            INSERT INTO people_projects (person_id, project, relationship)
                            VALUES (%s, %s, %s)
                            """,
                            (pid, item["project"], item["relationship"]),
                        )
                if replace_links and parsed_teams is not None:
                    conn.execute(
                        "DELETE FROM people_teams WHERE person_id = %s", (pid,)
                    )
                    for item in parsed_teams:
                        conn.execute(
                            """
                            INSERT INTO people_teams (person_id, team_id, team_role)
                            VALUES (%s, %s, %s)
                            """,
                            (pid, item["team_id"], item["team_role"]),
                        )
                if replace_links and parsed_expertise is not None:
                    conn.execute(
                        "DELETE FROM people_expertise "
                        "WHERE person_id = %s AND source = 'manual'",
                        (pid,),
                    )
                    for item in parsed_expertise:
                        conn.execute(
                            """
                            INSERT INTO people_expertise (
                              person_id, topic, source, project, evidence_ref
                            ) VALUES (%s, %s, 'manual', %s, '')
                            """,
                            (pid, item["topic"], item["project"]),
                        )
                conn.commit()
            except UniqueViolation as exc:
                conn.rollback()
                raise ValidationError(
                    "A person with that login or email already exists"
                ) from exc

        self.write_audit(  # type: ignore[attr-defined]
            action="people.update" if existing else "people.create",
            user=actor,
            target_type="person",
            target_id=str(pid),
            detail={"display_name": display_name, "status": status},
        )
        return self.get_person(pid, user=actor)

    def sync_person_from_user_profile(self, user: User) -> None:
        """Keep a linked directory row in sync when a login profile is edited."""
        try:
            with self.connect() as conn:  # type: ignore[attr-defined]
                row = conn.execute(
                    "SELECT id, display_name FROM people WHERE user_id = %s",
                    (user.id,),
                ).fetchone()
                if row is None:
                    return
                name = (user.display_name or "").strip() or user.username
                conn.execute(
                    """
                    UPDATE people
                       SET display_name = %s, email = %s, notes = %s, updated_at = %s
                     WHERE id = %s
                    """,
                    (name[:120], user.email or "", user.notes or "", utc_now(), int(row["id"])),
                )
                conn.commit()
        except UndefinedTable:
            return
