"""Phase 11.5 governance MVP: retention, PII report, access review, per-space export/delete.

Rules:
* Org admins (admin / super_admin) may govern any space; a space's Project admin may
  see its reports, export it and set its retention. Bots never govern.
* Delete is org-admin only, needs the space name typed as confirmation, always writes a
  pre-delete export first, and is never run by any scheduler.
* Retention never deletes memories: it rejects old pending drafts, soft-expires old
  connector-made memories (valid_until) and prunes old search/LLM logs. Automatic
  retention is off unless CENTRALBRAIN_RETENTION_AUTO=on.
* Reports contain counts and ids only, never memory content.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import ForbiddenError, User, ValidationError

POLICY_FIELDS = ("pending_draft_days", "connector_memory_days", "log_days")
LOG_TABLES = ("memory_search_logs", "search_engine_logs", "memory_llm_usage_logs")
# Tables with a ``project`` column whose rows belong to the space (memories handled separately).
SPACE_TABLES = (
    "memory_drafts", "memory_decisions", "eval_runs", "eval_questions", "memory_experience_events",
    "memory_learning_policies", "memory_learning_proposals", "memory_reprocess_jobs",
    "memory_search_logs", "search_engine_logs", "memory_llm_usage_logs",
)
PII_SCAN_LIMIT = 5000


def retention_auto() -> bool:
    return (os.environ.get("CENTRALBRAIN_RETENTION_AUTO") or "off").strip().lower() in ("1", "on", "true", "yes")


def exports_dir() -> Path:
    return Path(os.environ.get("CENTRALBRAIN_EXPORTS_DIR") or "/data/exports")


def _iso_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _jsonable(v: Any) -> Any:
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


class GovernanceMixin:
    # --- rights ---------------------------------------------------------------------

    def can_govern_space(self, user: User, project: str) -> bool:
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        return self.effective_project_scopes(user).get(project) == "admin"  # type: ignore[attr-defined]

    def _require_govern(self, user: User, project: str) -> str:
        if self.get_project_by_name(project) is None:  # type: ignore[attr-defined]
            raise KeyError(f"Space '{project}' not found")
        if not self.can_govern_space(user, project):
            raise ForbiddenError("Forbidden: governance needs an admin or the space's Project admin")
        return project

    def governed_spaces(self, user: User) -> list[str]:
        names = [p["name"] for p in self.list_projects(user=None)]  # type: ignore[attr-defined]
        return [n for n in names if self.can_govern_space(user, n)]

    def _log_action(self, project: str, action: str, actor: User | None, counts: dict, *,
                    trigger: str = "manual", export_file: str = "") -> None:
        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute(
                "INSERT INTO governance_actions (project, action, actor_id, trigger, counts, export_file) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, %s)",
                (project, action, actor.id if actor else None, trigger, json.dumps(counts), export_file),
            )
            conn.commit()
        self.write_audit(action=f"governance.{action}", user=actor, project=project,  # type: ignore[attr-defined]
                         target_type="space", target_id=project, detail={"counts": counts, "trigger": trigger})

    def list_governance_actions(self, project: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT g.*, u.username FROM governance_actions g LEFT JOIN users u ON u.id = g.actor_id "
                "WHERE g.project = %s ORDER BY g.id DESC LIMIT %s", (project, limit)).fetchall()
        return [{k: _jsonable(v) for k, v in dict(r).items()} for r in rows]

    # --- retention ------------------------------------------------------------------

    def get_space_policy(self, project: str) -> dict[str, Any]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute("SELECT * FROM space_policies WHERE project = %s", (project,)).fetchone()
        base = {"project": project, **{f: None for f in POLICY_FIELDS}}
        if row:
            base.update({k: _jsonable(v) for k, v in dict(row).items()})
        return base

    def set_space_policy(self, project: str, *, actor: User, **days: Any) -> dict[str, Any]:
        self._require_govern(actor, project)
        vals: dict[str, int | None] = {}
        for f in POLICY_FIELDS:
            raw = days.get(f)
            if raw in (None, "", 0, "0"):
                vals[f] = None
                continue
            try:
                n = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"{f}: whole number of days (1-3650) or empty") from exc
            if not 1 <= n <= 3650:
                raise ValidationError(f"{f}: whole number of days (1-3650) or empty")
            vals[f] = n
        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute(
                "INSERT INTO space_policies (project, pending_draft_days, connector_memory_days, log_days, updated_by) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (project) DO UPDATE SET "
                "pending_draft_days = EXCLUDED.pending_draft_days, connector_memory_days = EXCLUDED.connector_memory_days, "
                "log_days = EXCLUDED.log_days, updated_by = EXCLUDED.updated_by, updated_at = NOW()",
                (project, vals["pending_draft_days"], vals["connector_memory_days"], vals["log_days"], actor.id),
            )
            conn.commit()
        self.write_audit(action="governance.policy", user=actor, project=project,  # type: ignore[attr-defined]
                         target_type="space", target_id=project, detail=vals)
        return self.get_space_policy(project)

    def apply_retention(self, project: str, *, actor: User | None, dry_run: bool = True,
                        trigger: str = "manual") -> dict[str, int]:
        """Counts what the policy affects; with dry_run=False also applies it. Never deletes memories."""
        if actor is not None:
            self._require_govern(actor, project)
        pol = self.get_space_policy(project)
        counts = {"drafts_rejected": 0, "connector_memories_expired": 0, "logs_pruned": 0}
        now = utc_now()
        with self.connect() as conn:  # type: ignore[attr-defined]
            if pol["pending_draft_days"]:
                cut = _iso_days_ago(int(pol["pending_draft_days"]))
                where = "project = %s AND status = 'pending' AND created_at < %s"
                if dry_run:
                    counts["drafts_rejected"] = conn.execute(
                        f"SELECT COUNT(*) n FROM memory_drafts WHERE {where}", (project, cut)).fetchone()["n"]
                else:
                    counts["drafts_rejected"] = conn.execute(
                        f"UPDATE memory_drafts SET status = 'rejected', reviewed_at = %s, "
                        f"decision_reason = decision_reason || ' [expired by retention policy]' WHERE {where}",
                        (now, project, cut)).rowcount
            if pol["connector_memory_days"]:
                cut = _iso_days_ago(int(pol["connector_memory_days"]))
                where = ("project = %s AND source = 'connector' AND status = 'active' AND created_at < %s "
                         "AND (valid_until IS NULL OR valid_until = '')")
                if dry_run:
                    counts["connector_memories_expired"] = conn.execute(
                        f"SELECT COUNT(*) n FROM memories WHERE {where}", (project, cut)).fetchone()["n"]
                else:
                    counts["connector_memories_expired"] = conn.execute(
                        f"UPDATE memories SET valid_until = %s, updated_at = %s WHERE {where}",
                        (now, now, project, cut)).rowcount
            if pol["log_days"]:
                cut = _iso_days_ago(int(pol["log_days"]))
                for t in LOG_TABLES:
                    if dry_run:
                        counts["logs_pruned"] += conn.execute(
                            f"SELECT COUNT(*) n FROM {t} WHERE project = %s AND created_at < %s",
                            (project, cut)).fetchone()["n"]
                    else:
                        counts["logs_pruned"] += conn.execute(
                            f"DELETE FROM {t} WHERE project = %s AND created_at < %s", (project, cut)).rowcount
            conn.commit()
        self._log_action(project, "retention_preview" if dry_run else "retention_apply", actor, counts, trigger=trigger)
        return counts

    def run_auto_retention(self) -> dict[str, dict[str, int]]:
        """Scheduler hook; only when CENTRALBRAIN_RETENTION_AUTO=on. Never deletes memories."""
        if not retention_auto():
            return {}
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT project FROM space_policies WHERE COALESCE(pending_draft_days, connector_memory_days, log_days) "
                "IS NOT NULL").fetchall()
        return {r["project"]: self.apply_retention(r["project"], actor=None, dry_run=False, trigger="schedule")
                for r in rows}

    # --- PII report -----------------------------------------------------------------

    def pii_report(self, project: str, *, actor: User) -> dict[str, Any]:
        from central_brain.capabilities.connectors.scrub import looks_secret, redact_pii

        self._require_govern(actor, project)
        out: dict[str, Any] = {"project": project, "redacted_at_import": {}, "rejected_at_import": {},
                               "untrusted_items": 0, "residual": {"memories": {}, "drafts": {}},
                               "residual_ids": {"memories": [], "drafts": []}, "secret_like": {"memories": [], "drafts": []},
                               "scanned": {"memories": 0, "drafts": 0}}
        with self.connect() as conn:  # type: ignore[attr-defined]
            for r in conn.execute(
                "SELECT ci.pii_counts, ci.status, ci.reject_reason, ci.untrusted FROM connector_items ci "
                "JOIN connectors c ON c.id = ci.connector_id WHERE c.project = %s", (project,)).fetchall():
                for k, v in (r["pii_counts"] or {}).items():
                    out["redacted_at_import"][k] = out["redacted_at_import"].get(k, 0) + int(v or 0)
                if r["status"] == "rejected":
                    reason = (r["reject_reason"] or "rejected").split(":")[0][:40]
                    out["rejected_at_import"][reason] = out["rejected_at_import"].get(reason, 0) + 1
                if r["untrusted"]:
                    out["untrusted_items"] += 1
            mems = conn.execute("SELECT id, content FROM memories WHERE project = %s AND status = 'active' "
                                "ORDER BY id LIMIT %s", (project, PII_SCAN_LIMIT)).fetchall()
            drafts = conn.execute("SELECT id, content FROM memory_drafts WHERE project = %s AND status = 'pending' "
                                  "ORDER BY id LIMIT %s", (project, PII_SCAN_LIMIT)).fetchall()
        for kind, rows in (("memories", mems), ("drafts", drafts)):
            out["scanned"][kind] = len(rows)
            for r in rows:
                _text, found = redact_pii(r["content"] or "")
                if found:
                    for k, v in found.items():
                        out["residual"][kind][k] = out["residual"][kind].get(k, 0) + v
                    if len(out["residual_ids"][kind]) < 200:
                        out["residual_ids"][kind].append(int(r["id"]))
                if looks_secret(r["content"] or "") and len(out["secret_like"][kind]) < 200:
                    out["secret_like"][kind].append(int(r["id"]))
        return out

    # --- access review --------------------------------------------------------------

    def access_review(self, project: str, *, actor: User) -> dict[str, Any]:
        self._require_govern(actor, project)
        stale = datetime.now(timezone.utc) - timedelta(days=90)
        people: list[dict[str, Any]] = []
        with self.connect() as conn:  # type: ignore[attr-defined]
            users = conn.execute(
                "SELECT u.id, u.username, u.role, u.status, u.token_last_used_at, u.token_expires_at, "
                "b.status AS bot_status, b.quarantined_at, o.username AS owner "
                "FROM users u LEFT JOIN bot_profiles b ON b.user_id = u.id LEFT JOIN users o ON o.id = b.owner_user_id "
                "ORDER BY LOWER(u.username)").fetchall()
            direct = {r["user_id"]: (r["scope"] or "admin") for r in conn.execute(
                "SELECT user_id, scope FROM user_projects WHERE project = %s", (project,)).fetchall()}
            teams = conn.execute(
                "SELECT t.slug, tp.scope, tp.lead_scope, (SELECT COUNT(*) FROM team_members m WHERE m.team_id = t.id) n "
                "FROM team_projects tp JOIN teams t ON t.id = tp.team_id WHERE tp.project = %s ORDER BY t.slug",
                (project,)).fetchall()
            bot_last = {r["user_id"]: r["last"] for r in conn.execute(
                "SELECT user_id, MAX(last_used_at) AS last FROM user_tokens WHERE revoked_at IS NULL GROUP BY user_id"
            ).fetchall()}
        for r in users:
            u = self.get_user_by_id(int(r["id"]))  # type: ignore[attr-defined]
            if u is None:
                continue
            eff = self.effective_project_scopes(u).get(project)  # type: ignore[attr-defined]
            via = []
            if u.is_super_admin or r["role"] == "admin":
                via.append("org admin")
                eff = eff or "admin"
            if r["id"] in direct:
                via.append("direct")
            if eff and not via:
                via.append("team")
            if not eff:
                continue
            last = bot_last.get(r["id"]) or r["token_last_used_at"]
            flags = []
            if r["status"] != "active":
                flags.append("user disabled but still granted")
            if r["role"] == "service" and r["bot_status"] == "quarantined":
                flags.append("bot quarantined")
            if last is None:
                flags.append("never used")
            elif last < stale:
                flags.append("unused 90+ days")
            if eff == "admin" and r["role"] == "service":
                flags.append("bot with admin scope")
            people.append({"username": r["username"], "kind": "bot" if r["role"] == "service" else "person",
                           "role": r["role"], "scope": eff, "via": via, "owner": r["owner"] or "",
                           "last_used": _jsonable(last) or "", "flags": flags})
        return {"project": project, "principals": people,
                "teams": [{"team": t["slug"], "scope": t["scope"], "lead_scope": t["lead_scope"], "members": t["n"]}
                          for t in teams],
                "flagged": sum(1 for p in people if p["flags"])}

    # --- export / delete ------------------------------------------------------------

    def export_space(self, project: str, *, actor: User | None, log: bool = True) -> dict[str, Any]:
        if actor is not None:
            self._require_govern(actor, project)
        skip = {"embedding", "search_vector"}
        with self.connect() as conn:  # type: ignore[attr-defined]
            def rows(sql: str, args: tuple) -> list[dict[str, Any]]:
                return [{k: _jsonable(v) for k, v in dict(r).items() if k not in skip}
                        for r in conn.execute(sql, args).fetchall()]

            mems = rows("SELECT * FROM memories WHERE project = %s ORDER BY id", (project,))
            ids = [m["id"] for m in mems] or [0]
            data = {
                "format": "centralbrain-space-export/1", "project": project, "exported_at": utc_now(),
                "space": rows("SELECT * FROM projects WHERE name = %s", (project,)),
                "memories": mems,
                "links": rows("SELECT * FROM memory_links WHERE from_memory_id = ANY(%s) OR to_memory_id = ANY(%s) "
                              "ORDER BY id", (ids, ids)),
                "versions": rows("SELECT * FROM memory_versions WHERE memory_id = ANY(%s) ORDER BY id", (ids,)),
                "drafts": rows("SELECT * FROM memory_drafts WHERE project = %s ORDER BY id", (project,)),
                "memory_sources": rows("SELECT * FROM memory_sources WHERE memory_id = ANY(%s)", (ids,)),
                "connectors": rows("SELECT id, kind, name, project, config, secret_ref, schedule, status, created_at "
                                   "FROM connectors WHERE project = %s ORDER BY id", (project,)),
                "connector_items": rows(
                    "SELECT ci.* FROM connector_items ci JOIN connectors c ON c.id = ci.connector_id "
                    "WHERE c.project = %s ORDER BY ci.id", (project,)),
                "eval_questions": rows("SELECT * FROM eval_questions WHERE project = %s ORDER BY id", (project,)),
                "grants": rows("SELECT u.username, up.scope FROM user_projects up JOIN users u ON u.id = up.user_id "
                               "WHERE up.project = %s", (project,)),
                "team_grants": rows("SELECT t.slug, tp.scope, tp.lead_scope FROM team_projects tp "
                                    "JOIN teams t ON t.id = tp.team_id WHERE tp.project = %s", (project,)),
                "policy": [self.get_space_policy(project)],
                "client_record": rows("SELECT * FROM client_records WHERE project = %s", (project,)),
            }
        data["counts"] = {k: len(v) for k, v in data.items() if isinstance(v, list)}
        if log:
            self._log_action(project, "export", actor, data["counts"])
        return data

    def delete_space_preview(self, project: str, *, actor: User) -> dict[str, int]:
        if not actor.is_org_admin or actor.is_service:
            raise ForbiddenError("Forbidden: only admins delete a space's data")
        self._require_govern(actor, project)
        with self.connect() as conn:  # type: ignore[attr-defined]
            q = lambda sql: int(conn.execute(sql, (project,)).fetchone()["n"])  # noqa: E731
            counts = {"memories": q("SELECT COUNT(*) n FROM memories WHERE project = %s"),
                      "connectors": q("SELECT COUNT(*) n FROM connectors WHERE project = %s")}
            for t in SPACE_TABLES:
                counts[t] = q(f"SELECT COUNT(*) n FROM {t} WHERE project = %s")
        return counts

    def delete_space_data(self, project: str, *, actor: User, confirm: str, acknowledge: bool) -> dict[str, Any]:
        """Hard-delete a space's data after explicit confirmation. Keeps the space, grants and audit log."""
        if not actor.is_org_admin or actor.is_service:
            raise ForbiddenError("Forbidden: only admins delete a space's data")
        self._require_govern(actor, project)
        if (confirm or "").strip() != project or not acknowledge:
            raise ValidationError("Type the exact space name and tick the box to confirm deletion")
        with self.connect() as conn:  # type: ignore[attr-defined]
            running = conn.execute("SELECT COUNT(*) n FROM connector_runs r JOIN connectors c ON c.id = r.connector_id "
                                   "WHERE c.project = %s AND r.status = 'running'", (project,)).fetchone()["n"]
        if running:
            raise ValidationError("A connector for this space is running; pause it and try again")
        snapshot = self.export_space(project, actor=None, log=False)
        exports_dir().mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in project)
        path = exports_dir() / f"pre-delete-{safe}-{stamp}.json"
        path.write_text(json.dumps(snapshot, default=str), encoding="utf-8")
        counts: dict[str, int] = {}
        with self.connect() as conn:  # type: ignore[attr-defined]
            ids = [int(r["id"]) for r in conn.execute("SELECT id FROM memories WHERE project = %s",
                                                      (project,)).fetchall()] or [0]
            conn.execute("UPDATE memories SET superseded_by = NULL WHERE superseded_by = ANY(%s) AND project <> %s",
                         (ids, project))
            counts["memory_sources"] = conn.execute("DELETE FROM memory_sources WHERE memory_id = ANY(%s)",
                                                    (ids,)).rowcount
            conn.execute("UPDATE connector_items SET memory_id = NULL WHERE memory_id = ANY(%s)", (ids,))
            counts["connectors"] = conn.execute("DELETE FROM connectors WHERE project = %s", (project,)).rowcount
            for t in SPACE_TABLES:
                counts[t] = conn.execute(f"DELETE FROM {t} WHERE project = %s", (project,)).rowcount
            conn.execute("UPDATE memories SET superseded_by = NULL WHERE project = %s", (project,))
            counts["memories"] = conn.execute("DELETE FROM memories WHERE project = %s", (project,)).rowcount
            conn.commit()
        self._log_action(project, "delete", actor, counts, export_file=path.name)
        return {"counts": counts, "export_file": path.name}
