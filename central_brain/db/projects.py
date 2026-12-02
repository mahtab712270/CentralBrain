"""Project repository methods mixed into the Database facade."""

from __future__ import annotations

from typing import Any, Optional

from central_brain.db.util import utc_now
from central_brain.models import (
    Project,
    User,
    validate_description,
    validate_notes,
    validate_project,
)


class ProjectsMixin:
    def _row_to_project(self, row: Any) -> Project:
        return Project(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            notes=row["notes"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            kind=(row.get("kind") if hasattr(row, "get") else None) or "client",
            owner_user_id=row.get("owner_user_id") if hasattr(row, "get") else None,
        )

    def ensure_project(self, name: str) -> Project:
        name = validate_project(name)
        existing = self.get_project_by_name(name)
        if existing:
            return existing
        now = utc_now()
        with self.connect() as conn:
            pid = self._insert_returning_id(
                conn,
                """
                INSERT INTO projects (name, description, notes, created_at, updated_at)
                VALUES (%s, '', '', %s, %s)
                """,
                (name, now, now),
            )
            conn.commit()
        project = self.get_project(pid)
        assert project is not None
        return project

    def get_project(self, project_id: int) -> Optional[Project]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE id = %s", (project_id,)
            ).fetchone()
        return self._row_to_project(row) if row else None

    def get_project_by_name(self, name: str) -> Optional[Project]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM projects WHERE name = %s", (name.strip(),)
            ).fetchone()
        return self._row_to_project(row) if row else None

    def list_projects(self, user: User | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if user is None or user.is_super_admin:
                rows = conn.execute(
                    "SELECT * FROM projects ORDER BY LOWER(name)"
                ).fetchall()
            else:
                # Direct memberships plus team grants (Phase 11.1, when enabled).
                names = self.accessible_project_names(user)
                rows = (
                    conn.execute(
                        "SELECT * FROM projects WHERE name = ANY(%s) ORDER BY LOWER(name)",
                        (names,),
                    ).fetchall()
                    if names
                    else []
                )
        result = []
        for row in rows:
            project = self._row_to_project(row)
            d = project.to_dict()
            with self.connect() as conn:
                d["memory_count"] = conn.execute(
                    "SELECT COUNT(*) AS c FROM memories WHERE project = %s",
                    (project.name,),
                ).fetchone()["c"]
                d["user_count"] = conn.execute(
                    "SELECT COUNT(*) AS c FROM user_projects WHERE project = %s",
                    (project.name,),
                ).fetchone()["c"]
            result.append(d)
        return result

    def create_project(
        self,
        name: str,
        description: str = "",
        notes: str = "",
    ) -> Project:
        name = validate_project(name)
        description = validate_description(description)
        notes = validate_notes(notes)
        if self.get_project_by_name(name):
            raise ValueError(f"Project '{name}' already exists")
        now = utc_now()
        with self.connect() as conn:
            pid = self._insert_returning_id(
                conn,
                """
                INSERT INTO projects (name, description, notes, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (name, description, notes, now, now),
            )
            conn.commit()
        project = self.get_project(pid)
        assert project is not None
        return project

    def update_project(
        self,
        project_id: int,
        description: str = "",
        notes: str = "",
        new_name: str = "",
    ) -> Project:
        existing = self.get_project(project_id)
        if existing is None:
            raise KeyError(f"Project {project_id} not found")
        description = validate_description(description)
        notes = validate_notes(notes)
        name = existing.name
        if new_name.strip() and new_name.strip() != existing.name:
            name = validate_project(new_name)
            conflict = self.get_project_by_name(name)
            if conflict and conflict.id != project_id:
                raise ValueError(f"Project '{name}' already exists")
            with self.connect() as conn:
                conn.execute(
                    "UPDATE memories SET project = %s WHERE project = %s",
                    (name, existing.name),
                )
                conn.execute(
                    "UPDATE modules SET project = %s WHERE project = %s",
                    (name, existing.name),
                )
                conn.execute(
                    "UPDATE user_projects SET project = %s WHERE project = %s",
                    (name, existing.name),
                )
                conn.execute(
                    "UPDATE team_projects SET project = %s WHERE project = %s",
                    (name, existing.name),
                )
                conn.commit()
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE projects
                SET name = %s, description = %s, notes = %s, updated_at = %s
                WHERE id = %s
                """,
                (name, description, notes, now, project_id),
            )
            conn.commit()
        project = self.get_project(project_id)
        assert project is not None
        return project

    def delete_project(self, project_id: int) -> bool:
        existing = self.get_project(project_id)
        if existing is None:
            return False
        with self.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM memories WHERE project = %s",
                (existing.name,),
            ).fetchone()["c"]
            if count > 0:
                raise ValueError(
                    f"Cannot delete project '{existing.name}': {count} memories still reference it"
                )
            mod_count = conn.execute(
                "SELECT COUNT(*) AS c FROM modules WHERE project = %s",
                (existing.name,),
            ).fetchone()["c"]
            if mod_count > 0:
                raise ValueError(
                    f"Cannot delete project '{existing.name}': {mod_count} modules still reference it"
                )
            conn.execute(
                "DELETE FROM user_projects WHERE project = %s", (existing.name,)
            )
            conn.execute(
                "DELETE FROM team_projects WHERE project = %s", (existing.name,)
            )
            cur = conn.execute("DELETE FROM projects WHERE id = %s", (project_id,))
            deleted = cur.rowcount > 0
            conn.commit()
            return deleted

    def list_project_users(self, project_name: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.username, u.display_name, u.role, u.status
                FROM user_projects up
                JOIN users u ON u.id = up.user_id
                WHERE up.project = %s
                ORDER BY LOWER(u.username)
                """,
                (project_name,),
            ).fetchall()
        return [dict(r) for r in rows]

