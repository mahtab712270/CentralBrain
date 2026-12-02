"""Phase 11.6 client records: one per client space (projects.kind = 'client').

Anyone who can read the space can read its record; org admins and the space's
Project admin can edit it. Bots read only. The "facts" panel is computed from
confirmed memories (counts, recent decisions with ids) so nothing is invented.
"""

from __future__ import annotations

import re
from typing import Any

from central_brain.models import ForbiddenError, User, ValidationError

STATUSES = ("prospect", "active", "paused", "former")
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})?$")
TEXT_LIMITS = {"display_name": 120, "industry": 120, "services": 1000, "notes": 4000}


def _j(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


class ClientsMixin:
    def _can_read_space(self, user: User, project: str) -> bool:
        if user.is_super_admin:
            return True
        return project in self.accessible_project_names(user)  # type: ignore[attr-defined]

    def can_edit_client(self, user: User, project: str) -> bool:
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        return self.effective_project_scopes(user).get(project) == "admin"  # type: ignore[attr-defined]

    def list_clients(self, *, user: User) -> list[dict[str, Any]]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT p.name, p.description, c.display_name, c.status, c.industry, c.updated_at, "
                "(SELECT COUNT(*) FROM memories m WHERE m.project = p.name AND m.status = 'active') AS memories "
                "FROM projects p LEFT JOIN client_records c ON c.project = p.name "
                "WHERE p.kind = 'client' ORDER BY LOWER(p.name)").fetchall()
        return [{k: _j(v) for k, v in dict(r).items()} for r in rows if self._can_read_space(user, r["name"])]

    def get_client_record(self, project: str, *, user: User) -> dict[str, Any]:
        proj = self.get_project_by_name(project)  # type: ignore[attr-defined]
        if proj is None or getattr(proj, "kind", "client") != "client":
            raise KeyError(f"Client '{project}' not found")
        if not self._can_read_space(user, project):
            raise ForbiddenError("Forbidden: you cannot see this client")
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT c.*, o.username AS account_owner FROM client_records c "
                "LEFT JOIN users o ON o.id = c.account_owner_id WHERE c.project = %s", (project,)).fetchone()
            cats = conn.execute("SELECT category, COUNT(*) n FROM memories WHERE project = %s AND status = 'active' "
                                "GROUP BY category ORDER BY 2 DESC", (project,)).fetchall()
            recent = conn.execute(
                "SELECT id, category, LEFT(content, 160) AS lead, updated_at FROM memories WHERE project = %s "
                "AND status = 'active' AND category IN ('decision', 'business_rule') ORDER BY updated_at DESC LIMIT 8",
                (project,)).fetchall()
            pending = conn.execute("SELECT COUNT(*) n FROM memory_drafts WHERE project = %s AND status = 'pending'",
                                   (project,)).fetchone()["n"]
            last = conn.execute("SELECT MAX(updated_at) AS t FROM memories WHERE project = %s", (project,)).fetchone()["t"]
            conns = conn.execute("SELECT name, kind, status, last_sync_at FROM connectors WHERE project = %s ORDER BY name",
                                 (project,)).fetchall()
        rec = {k: _j(v) for k, v in dict(row).items()} if row else {
            "project": project, "display_name": "", "status": "active", "industry": "", "services": "",
            "account_owner": None, "start_date": "", "renewal_date": "", "notes": "", "tags": []}
        rec["exists"] = row is not None
        rec["facts"] = {"memories_by_category": {r["category"]: r["n"] for r in cats},
                        "recent_decisions": [{"memory_id": r["id"], "category": r["category"], "lead": r["lead"],
                                              "updated_at": r["updated_at"]} for r in recent],
                        "pending_drafts": pending, "last_activity": last,
                        "connectors": [{k: _j(v) for k, v in dict(c).items()} for c in conns]}
        rec["can_edit"] = self.can_edit_client(user, project)
        return rec

    def save_client_record(self, project: str, *, actor: User, **fields: Any) -> dict[str, Any]:
        proj = self.get_project_by_name(project)  # type: ignore[attr-defined]
        if proj is None or getattr(proj, "kind", "client") != "client":
            raise KeyError(f"Client '{project}' not found")
        if not self.can_edit_client(actor, project):
            raise ForbiddenError("Forbidden: only admins or the client's Project admin edit the record")
        vals: dict[str, Any] = {}
        for f, lim in TEXT_LIMITS.items():
            v = str(fields.get(f, "") or "").strip()
            if len(v) > lim:
                raise ValidationError(f"{f}: at most {lim} characters")
            vals[f] = v
        status = str(fields.get("status", "active") or "active")
        if status not in STATUSES:
            raise ValidationError(f"status must be one of {', '.join(STATUSES)}")
        vals["status"] = status
        for f in ("start_date", "renewal_date"):
            v = str(fields.get(f, "") or "").strip()
            if not _DATE.match(v):
                raise ValidationError(f"{f}: YYYY-MM-DD or empty")
            vals[f] = v
        owner = str(fields.get("account_owner", "") or "").strip()
        owner_id = None
        if owner:
            u = self.get_user_by_username(owner)  # type: ignore[attr-defined]
            if u is None or u.is_service:
                raise ValidationError("account_owner must be a person's username")
            owner_id = u.id
        tags = fields.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        tags = [str(t)[:40] for t in tags][:20]
        import json

        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute(
                "INSERT INTO client_records (project, display_name, status, industry, services, account_owner_id, "
                "start_date, renewal_date, notes, tags, updated_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) "
                "ON CONFLICT (project) DO UPDATE SET display_name=EXCLUDED.display_name, status=EXCLUDED.status, "
                "industry=EXCLUDED.industry, services=EXCLUDED.services, account_owner_id=EXCLUDED.account_owner_id, "
                "start_date=EXCLUDED.start_date, renewal_date=EXCLUDED.renewal_date, notes=EXCLUDED.notes, "
                "tags=EXCLUDED.tags, updated_by=EXCLUDED.updated_by, updated_at=NOW()",
                (project, vals["display_name"], vals["status"], vals["industry"], vals["services"], owner_id,
                 vals["start_date"], vals["renewal_date"], vals["notes"], json.dumps(tags), actor.id),
            )
            conn.commit()
        self.write_audit(action="client.save", user=actor, project=project, target_type="client",  # type: ignore[attr-defined]
                         target_id=project, detail={"status": vals["status"]})
        return self.get_client_record(project, user=actor)
