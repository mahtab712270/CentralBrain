"""Role-aware UI capabilities (Phase 10).

The web UI asks ``Caps`` what to show. Answers follow the *strict* RBAC
matrix in :mod:`central_brain.rbac` regardless of the shadow/enforce mode,
so the UI already looks like enforce while shadow mode still lets the
server allow legacy access. Server-side checks stay authoritative; this
module only decides menus, buttons and pages.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Optional

from central_brain import rbac
from central_brain.models import SCOPE_RANK, User
from central_brain.rbac import P, Permission

ROLE_LABELS = {
    rbac.ROLE_SUPER_ADMIN: "Owner",
    rbac.ROLE_ADMIN: "Admin",
    rbac.ROLE_USER: "Member",
    rbac.ROLE_SERVICE: "Bot",
}

_db_ref: list[Any] = []
_cache: ContextVar[Optional["Caps"]] = ContextVar("centralbrain_ui_caps", default=None)


def bind_db(db: Any) -> None:
    """Remember the Database used by the UI (set when routes are built)."""
    _db_ref[:] = [db]


def reset() -> None:
    _cache.set(None)


@dataclass
class Caps:
    user: User
    scopes: dict[str, str] = field(default_factory=dict)

    # --- identity -----------------------------------------------------
    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.user.role, self.user.role)

    @property
    def is_owner(self) -> bool:
        return self.user.is_super_admin

    @property
    def is_org_admin(self) -> bool:
        return self.user.is_org_admin

    @property
    def mode(self) -> str:
        return rbac.mode()

    # --- projects -----------------------------------------------------
    def scope(self, project: str | None) -> str | None:
        if self.user.is_super_admin:
            return "admin"
        if not project:
            return None
        return self.scopes.get(project)

    def project_label(self, project: str) -> str:
        s = self.scope(project)
        return rbac.PROJECT_ROLE_LABELS.get(s or "", "No access")

    def projects_with(self, needed: str) -> list[str]:
        rank = SCOPE_RANK[needed]
        return sorted(
            (p for p, s in self.scopes.items() if SCOPE_RANK.get(s, 0) >= rank),
            key=str.lower,
        )

    @property
    def write_projects(self) -> list[str]:
        return self.projects_with("write")

    @property
    def admin_projects(self) -> list[str]:
        return self.projects_with("admin")

    # --- permission check --------------------------------------------
    def can(self, perm: Permission | str, project: str | None = None) -> bool:
        """Strict (enforce-mode) answer for showing an action in the UI.

        Without ``project`` a project-scoped permission is true when the user
        holds it on at least one project.
        """
        perm = Permission(perm)
        user = self.user
        if user.is_service:
            return False  # bots never use the web UI
        if user.is_super_admin:
            return True
        if perm in (P.PUBLIC, P.AUTHENTICATED):
            return True
        # Global grants first (org admin manages members of any project).
        if rbac.has_global(user, perm):
            return True
        if perm == P.AUDIT_VIEW:
            # Project admins see their own project's audit and stats.
            return self._meets("admin", project)
        needed = rbac.PROJECT_SCOPE.get(perm)
        if needed is None:
            return False
        return self._meets(needed, project)

    def _meets(self, needed: str, project: str | None) -> bool:
        rank = SCOPE_RANK[needed]
        if project:
            return SCOPE_RANK.get(self.scope(project) or "", 0) >= rank
        return any(SCOPE_RANK.get(s, 0) >= rank for s in self.scopes.values())

    def gates(self, project: str | None = None) -> dict[str, bool]:
        """Template gate map (``<!--cb:if memory.write-->``) for a project."""
        return {p.value: self.can(p, project) for p in Permission}


def build_caps(user: User, db: Any | None = None) -> Caps:
    db = db if db is not None else (_db_ref[0] if _db_ref else None)
    scopes: dict[str, str] = {}
    if db is not None:
        try:
            if user.is_super_admin:
                scopes = {str(p["name"]): "admin" for p in db.list_projects(None)}
            else:
                # direct memberships + team grants (Phase 11.1), bots capped
                scopes = dict(db.effective_project_scopes(user))
        except Exception:  # noqa: BLE001 - UI must still render
            scopes = {}
    return Caps(user=user, scopes=scopes)


def caps_for(user: User, db: Any | None = None) -> Caps:
    """Per-request cached capabilities for ``user``."""
    cached = _cache.get()
    if cached is not None and cached.user.id == user.id and cached.user.role == user.role:
        return cached
    caps = build_caps(user, db)
    _cache.set(caps)
    return caps
