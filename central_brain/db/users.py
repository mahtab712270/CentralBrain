"""User and project-ACL repository methods mixed into the Database facade."""

from __future__ import annotations

import os
import secrets
from typing import Any, Optional

from central_brain.db.util import utc_now
from central_brain.models import (
    SCOPE_RANK,
    ForbiddenError,
    User,
    hash_token,
    scope_covers,
    validate_display_name,
    validate_email,
    validate_notes,
    validate_project,
    validate_username,
)


def _service_ttl_days() -> int:
    from central_brain.rbac import SERVICE_TOKEN_TTL_DAYS

    return SERVICE_TOKEN_TTL_DAYS


def _iso(value: Any) -> str:
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


class UsersMixin:
    def _row_to_user(self, row: Any) -> User:
        keys = row.keys() if hasattr(row, "keys") else ()
        return User(
            id=row["id"],
            username=row["username"],
            role=row["role"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            display_name=row["display_name"] if "display_name" in keys else "",
            email=row["email"] if "email" in keys else "",
            notes=row["notes"] if "notes" in keys else "",
        )

    # --- Users / auth ---

    def ensure_super_admin(self) -> dict[str, str] | None:
        """Create first super_admin if none exists. Returns bootstrap info."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id FROM users WHERE role = 'super_admin' LIMIT 1"
            ).fetchone()
        if row:
            return None

        username = os.environ.get("CENTRALBRAIN_ADMIN_USER", "admin").strip() or "admin"
        username = validate_username(username)
        token = (os.environ.get("CENTRALBRAIN_ADMIN_TOKEN") or "").strip()
        source = "env"
        if not token and self.admin_token_path.exists():
            existing = self.admin_token_path.read_text(encoding="utf-8").strip()
            if existing:
                token = existing
                source = "file"
        if not token:
            token = secrets.token_urlsafe(32)
            source = "file"
            self.admin_token_path.parent.mkdir(parents=True, exist_ok=True)
            self.admin_token_path.write_text(token + "\n", encoding="utf-8")
            try:
                os.chmod(self.admin_token_path, 0o600)
            except OSError:
                pass
        elif source == "file" and not self.admin_token_path.exists():
            self.admin_token_path.parent.mkdir(parents=True, exist_ok=True)
            self.admin_token_path.write_text(token + "\n", encoding="utf-8")
            try:
                os.chmod(self.admin_token_path, 0o600)
            except OSError:
                pass

        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (
                  username, token_hash, role, status,
                  display_name, email, notes, created_at, updated_at
                ) VALUES (%s, %s, 'super_admin', 'active', '', '', '', %s, %s)
                """,
                (username, hash_token(token), now, now),
            )
            conn.commit()
        created = self.get_user_by_username(username)
        if created is not None:
            self.ensure_person_for_user(created, actor=created)
        return {
            "username": username,
            "token_source": source,
            "token_path": str(self.admin_token_path) if source == "file" else "",
        }

    def get_user_by_token(self, token: str) -> Optional[User]:
        if not token:
            return None
        # Phase 11.2: overlap rotation, last-used tracking and bot quarantine.
        return self.resolve_token(token)

    def get_user_by_id(self, user_id: int) -> Optional[User]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE id = %s", (user_id,)
            ).fetchone()
        return self._row_to_user(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[User]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = %s", (username.strip(),)
            ).fetchone()
        return self._row_to_user(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY LOWER(username)"
            ).fetchall()
        result = []
        for row in rows:
            user = self._row_to_user(row)
            d = user.to_dict()
            d["projects"] = self.list_user_projects(user.id)
            result.append(d)
        return result

    def create_user(
        self,
        username: str,
        role: str = "user",
        projects: list[str] | None = None,
        display_name: str = "",
        email: str = "",
        notes: str = "",
        project_scope: str = "admin",
        actor: User | None = None,
    ) -> tuple[User, str]:
        username = validate_username(username)
        display_name = validate_display_name(display_name)
        email = validate_email(email)
        notes = validate_notes(notes)
        from central_brain.rbac import GLOBAL_ROLES, SERVICE_TOKEN_TTL_DAYS

        if role not in GLOBAL_ROLES:
            raise ValueError("Invalid role")
        if self.get_user_by_username(username):
            raise ValueError(f"Username '{username}' already exists")

        token = secrets.token_urlsafe(32)
        now = utc_now()
        validated_projects = [
            validate_project(p) for p in (projects or [])
        ]
        for project in validated_projects:
            self.ensure_project(project)

        with self.connect() as conn:
            user_id = self._insert_returning_id(
                conn,
                """
                INSERT INTO users (
                  username, token_hash, role, status,
                  display_name, email, notes, created_at, updated_at,
                  token_expires_at
                ) VALUES (%s, %s, %s, 'active', %s, %s, %s, %s, %s,
                  CASE WHEN %s THEN NOW() + make_interval(days => %s) ELSE NULL END)
                """,
                (
                    username,
                    hash_token(token),
                    role,
                    display_name,
                    email,
                    notes,
                    now,
                    now,
                    role == "service",
                    SERVICE_TOKEN_TTL_DAYS,
                ),
            )
            initial_scope = (
                (project_scope or "admin").strip().lower() or "admin"
            )
            if initial_scope not in {"read", "write", "admin"}:
                raise ValueError(f"Invalid project scope '{initial_scope}'")
            if role == "service" and initial_scope == "admin":
                initial_scope = "write"
            for project in validated_projects:
                conn.execute(
                    """
                    INSERT INTO user_projects (user_id, project, scope, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, project) DO NOTHING
                    """,
                    (user_id, project, initial_scope, now),
                )
            conn.commit()
        user = self.get_user_by_id(user_id)
        assert user is not None
        if role != "service":
            self.ensure_person_for_user(user, actor=actor or user)
        self.write_audit(
            action="user.create",
            user=actor or user,
            target_type="user",
            target_id=str(user.id),
            detail={"role": role, "projects": validated_projects},
        )
        return user, token

    def update_user_profile(
        self,
        user_id: int,
        display_name: str = "",
        email: str = "",
        notes: str = "",
    ) -> User:
        if self.get_user_by_id(user_id) is None:
            raise KeyError(f"User {user_id} not found")
        display_name = validate_display_name(display_name)
        email = validate_email(email)
        notes = validate_notes(notes)
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET display_name = %s, email = %s, notes = %s, updated_at = %s
                WHERE id = %s
                """,
                (display_name, email, notes, now, user_id),
            )
            conn.commit()
        user = self.get_user_by_id(user_id)
        assert user is not None
        self.sync_person_from_user_profile(user)
        return user

    def regenerate_token(self, user_id: int) -> str:
        user = self.get_user_by_id(user_id)
        if user is None:
            raise KeyError(f"User {user_id} not found")
        token = secrets.token_urlsafe(32)
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE users
                   SET token_hash = %s, updated_at = %s, token_rotated_at = %s,
                       token_revoked_at = NULL,
                       token_expires_at = CASE
                           WHEN role = 'service' THEN NOW() + make_interval(days => %s)
                           WHEN token_expires_at IS NOT NULL AND token_expires_at <= NOW()
                               THEN NULL
                           ELSE token_expires_at END
                 WHERE id = %s
                """,
                (hash_token(token), now, now, _service_ttl_days(), user_id),
            )
            conn.commit()
        self.write_audit(action="token.rotate", user=user, target_type="user", target_id=str(user_id))
        return token

    def set_user_status(self, user_id: int, status: str) -> User:
        if status not in ("active", "disabled"):
            raise ValueError("Invalid status")
        user = self.get_user_by_id(user_id)
        if user is None:
            raise KeyError(f"User {user_id} not found")
        if user.is_super_admin and status == "disabled":
            with self.connect() as conn:
                count = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM users
                    WHERE role = 'super_admin' AND status = 'active'
                    """
                ).fetchone()["c"]
            if count <= 1:
                raise ValueError("Cannot disable the last active super_admin")
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET status = %s, updated_at = %s WHERE id = %s",
                (status, now, user_id),
            )
            conn.commit()
        updated = self.get_user_by_id(user_id)
        assert updated is not None
        self.write_audit(
            action="user.status",
            user=updated,
            target_type="user",
            target_id=str(user_id),
            detail={"status": status},
        )
        return updated

    def list_user_projects(self, user_id: int) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT project FROM user_projects
                WHERE user_id = %s
                ORDER BY LOWER(project)
                """,
                (user_id,),
            ).fetchall()
        return [r["project"] for r in rows]

    def assign_project(
        self,
        user_id: int,
        project: str,
        scope: str = "admin",
        *,
        actor: User | None = None,
    ) -> None:
        target = self.get_user_by_id(user_id)
        if target is None:
            raise KeyError(f"User {user_id} not found")
        project = validate_project(project)
        scope = (scope or "admin").strip().lower() or "admin"
        if scope not in {"read", "write", "admin"}:
            raise ValueError(f"Invalid project scope '{scope}'")
        if target.is_service and scope == "admin":
            scope = "write"  # service accounts are capped at Editor
        self.ensure_project(project)
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO user_projects (user_id, project, scope, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, project) DO UPDATE SET scope = EXCLUDED.scope
                """,
                (user_id, project, scope, now),
            )
            conn.commit()
        self.write_audit(
            action="project.member.set",
            user=actor or target,
            project=project,
            target_type="user",
            target_id=str(user_id),
            detail={"scope": scope},
        )

    def unassign_project(
        self, user_id: int, project: str, *, actor: User | None = None
    ) -> None:
        project = validate_project(project)
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM user_projects WHERE user_id = %s AND project = %s",
                (user_id, project),
            )
            conn.commit()
        self.write_audit(
            action="project.member.remove",
            user=actor or self.get_user_by_id(user_id),
            project=project,
            target_type="user",
            target_id=str(user_id),
        )

    def project_scope(self, user: User, project: str) -> str | None:
        """Return the user's SQL-granted scope, or 'admin' for super_admin."""
        if user.is_super_admin:
            return "admin"
        project = validate_project(project)
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT scope FROM user_projects
                WHERE user_id = %s AND project = %s
                """,
                (user.id, project),
            ).fetchone()
        direct = None if row is None else ((row["scope"] or "admin").strip().lower() or "admin")
        # Phase 11.1: team grants only add access (max of direct and team).
        team = self.team_project_scope(user, project)
        if direct is None and team is None:
            return None
        if direct is None or (team is not None and SCOPE_RANK.get(team, 0) > SCOPE_RANK.get(direct, 0)):
            granted = str(team)
        else:
            granted = direct
        from central_brain.rbac import effective_project_scope

        return effective_project_scope(user, granted)

    def can_access_project(self, user: User, project: str, scope: str = "read") -> bool:
        granted = self.project_scope(user, project)
        if granted is None:
            return False
        return scope_covers(granted, scope)

    def require_project_access(self, user: User, project: str, scope: str = "read") -> str:
        """Project ACL gate used by every project-scoped read and write.

        The needed scope is the larger of ``scope`` and the scope declared by
        the calling MCP tool / HTTP route (``central_brain.rbac``). Missing
        membership is always denied (as in 2.0). An insufficient project role
        is denied in ``enforce`` mode and logged as ``rbac.would_deny`` in
        ``shadow`` mode.
        """
        from central_brain import rbac

        project = validate_project(project)
        needed = (scope or "read").strip().lower() or "read"
        needed = rbac.max_scope(needed, rbac.required_scope())
        granted = self.project_scope(user, project)
        if granted is None:
            raise ForbiddenError("Forbidden: project not assigned")
        if scope_covers(granted, needed):
            return project
        permission = rbac.current_permission() or f"project.{needed}"
        if rbac.is_shadow():
            rbac.record_denial(
                user,
                permission=permission,
                project=project,
                reason=f"project role {granted} < {needed}",
                allowed=True,
            )
            return project
        rbac.record_denial(
            user,
            permission=permission,
            project=project,
            reason=f"project role {granted} < {needed}",
            allowed=False,
        )
        raise ForbiddenError(
            f"Forbidden: {permission} needs {rbac.PROJECT_ROLE_LABELS.get(needed, needed)} "
            f"on project '{project}'"
        )

    def require_project_write(self, user: User, project: str) -> str:
        return self.require_project_access(user, project, scope="write")

    def revoke_token(self, user_id: int) -> User:
        """Revoke the current token so it fails on the next request. Does not mint a new one."""
        user = self.get_user_by_id(user_id)
        if user is None:
            raise KeyError(f"User {user_id} not found")
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE users
                   SET token_revoked_at = %s, updated_at = %s
                 WHERE id = %s
                """,
                (now, now, user_id),
            )
            conn.commit()
        updated = self.get_user_by_id(user_id)
        assert updated is not None
        self.write_audit(
            action="token.revoke", user=updated, target_type="user", target_id=str(user_id)
        )
        return updated

    # --- Token admin (Phase 10) ---

    def list_token_status(self) -> list[dict[str, Any]]:
        """Token lifecycle per user for the admin Tokens screen (no hashes)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, username, display_name, role, status, created_at,
                       token_expires_at, token_revoked_at, token_rotated_at,
                       (token_expires_at IS NOT NULL AND token_expires_at <= NOW()) AS expired,
                       CASE WHEN token_expires_at IS NULL THEN NULL
                            ELSE CEIL(EXTRACT(EPOCH FROM (token_expires_at - NOW())) / 86400.0)
                       END AS days_left
                  FROM users
                 ORDER BY LOWER(username)
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["token_revoked_at"] is not None:
                state = "revoked"
            elif r["expired"]:
                state = "expired"
            elif r["status"] != "active":
                state = "disabled"
            else:
                state = "active"
            days_left = r["days_left"]
            out.append(
                {
                    "id": r["id"],
                    "username": r["username"],
                    "display_name": r["display_name"] or "",
                    "role": r["role"],
                    "status": r["status"],
                    "state": state,
                    "created_at": _iso(r["created_at"]),
                    "expires_at": _iso(r["token_expires_at"]),
                    "revoked_at": _iso(r["token_revoked_at"]),
                    "rotated_at": _iso(r["token_rotated_at"]),
                    "days_left": None if days_left is None else int(days_left),
                }
            )
        return out

    def set_token_expiry(
        self, user_id: int, days: int | None, *, actor: User | None = None
    ) -> User:
        """Set a token to expire ``days`` from now, or never (``None``).

        Bot (service) tokens always expire, at most SERVICE_TOKEN_TTL_DAYS.
        """
        target = self.get_user_by_id(user_id)
        if target is None:
            raise KeyError(f"User {user_id} not found")
        if actor is not None:
            self.assert_can_manage_user(actor, target)
        max_days = _service_ttl_days()
        if days is not None:
            days = int(days)
            if days < 1 or days > 3650:
                raise ValueError("Expiry must be between 1 and 3650 days")
        if target.is_service:
            if days is None:
                raise ValueError("Bot tokens must expire")
            if days > max_days:
                raise ValueError(f"Bot tokens expire within {max_days} days")
        now = utc_now()
        with self.connect() as conn:
            if days is None:
                conn.execute(
                    "UPDATE users SET token_expires_at = NULL, updated_at = %s WHERE id = %s",
                    (now, user_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE users
                       SET token_expires_at = NOW() + make_interval(days => %s),
                           updated_at = %s
                     WHERE id = %s
                    """,
                    (days, now, user_id),
                )
            conn.commit()
        self.write_audit(
            action="token.expiry",
            user=actor,
            target_type="user",
            target_id=str(user_id),
            detail={"username": target.username, "days": days},
        )
        updated = self.get_user_by_id(user_id)
        assert updated is not None
        return updated

    # --- RBAC (Phase 8) ---

    def set_user_role(self, user_id: int, role: str, *, actor: User | None = None) -> User:
        """Change a user's global role. Guards: valid role, never demote the
        last active super_admin, only a super_admin may grant/revoke
        super_admin, and service accounts keep at most Editor on projects."""
        from central_brain.rbac import GLOBAL_ROLES

        role = (role or "").strip().lower()
        if role not in GLOBAL_ROLES:
            raise ValueError("Invalid role")
        target = self.get_user_by_id(user_id)
        if target is None:
            raise KeyError(f"User {user_id} not found")
        if actor is not None:
            self.assert_can_manage_user(actor, target)
            if role == "super_admin" and not actor.is_super_admin:
                raise ForbiddenError("Forbidden: only a super_admin can grant super_admin")
        if target.role == role:
            return target
        if target.is_super_admin and target.status == "active":
            with self.connect() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) AS c FROM users WHERE role = 'super_admin' AND status = 'active'"
                ).fetchone()["c"]
            if count <= 1:
                raise ValueError("Cannot demote the last active super_admin")
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE users
                   SET role = %s, updated_at = %s, role_changed_at = %s,
                       granted_by = %s
                 WHERE id = %s
                """,
                (role, now, now, None if actor is None else actor.id, user_id),
            )
            if role == "service":
                conn.execute(
                    "UPDATE user_projects SET scope = 'write' WHERE user_id = %s AND scope = 'admin'",
                    (user_id,),
                )
            conn.commit()
        updated = self.get_user_by_id(user_id)
        assert updated is not None
        self.write_audit(
            action="user.role",
            user=actor or updated,
            target_type="user",
            target_id=str(user_id),
            detail={"from": target.role, "to": role},
        )
        return updated

    def assert_can_manage_user(self, actor: User, target: User) -> None:
        """Org admins manage everyone except super_admins; only a super_admin
        manages super_admins."""
        if actor.is_super_admin:
            return
        if not actor.is_org_admin:
            raise ForbiddenError("Forbidden: user.manage")
        if target.is_super_admin:
            raise ForbiddenError("Forbidden: only a super_admin can manage a super_admin")

    def list_project_members(self, project: str) -> list[dict[str, Any]]:
        project = validate_project(project)
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.username, u.display_name, u.role, u.status, up.scope
                  FROM user_projects up
                  JOIN users u ON u.id = up.user_id
                 WHERE up.project = %s
                 ORDER BY LOWER(u.username)
                """,
                (project,),
            ).fetchall()
        return [dict(r) for r in rows]

    def user_project_scopes(self, user_id: int) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT project, scope FROM user_projects WHERE user_id = %s ORDER BY LOWER(project)",
                (user_id,),
            ).fetchall()
        return {r["project"]: r["scope"] for r in rows}

    def list_audit(
        self,
        *,
        project: str = "",
        username: str = "",
        action: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if project:
            clauses.append("project = %s")
            params.append(project)
        if username:
            clauses.append("username = %s")
            params.append(username)
        if action:
            clauses.append("action LIKE %s")
            params.append(action.replace("%", "") + "%")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, at, user_id, username, action, project, target_type,
                       target_id, ip, detail
                  FROM audit_log {where}
                 ORDER BY at DESC, id DESC
                 LIMIT %s
                """,  # noqa: S608 - clauses are fixed strings, values are parameters
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            at = d.get("at")
            d["at"] = at.isoformat() if hasattr(at, "isoformat") else str(at or "")
            out.append(d)
        return out

    def write_audit(
        self,
        *,
        action: str,
        user: User | None = None,
        project: str = "",
        target_type: str = "",
        target_id: str = "",
        ip: str = "",
        detail: dict | None = None,
    ) -> None:
        import json

        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_log (
                    at, user_id, username, action, project, target_type, target_id, ip, detail
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    now,
                    None if user is None else user.id,
                    "" if user is None else user.username,
                    action,
                    project or "",
                    target_type or "",
                    str(target_id or ""),
                    ip or "",
                    json.dumps(detail or {}),
                ),
            )
            conn.commit()

    def allowed_projects(self, user: User) -> list[str] | None:
        """None means all projects (super_admin)."""
        if user.is_super_admin:
            return None
        return self.accessible_project_names(user)

