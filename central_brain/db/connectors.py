"""Phase 11.3: connector rows, runs, items (hashes and counts only) and provenance."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

import psycopg

from central_brain.models import ForbiddenError, User, ValidationError, validate_project

CONNECTOR_KINDS = ("folder", "fake", "github", "gdrive", "gmail")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$")
_SCHEDULE = re.compile(r"^(manual|every:(\d{1,5}))$")
FAILURES_BEFORE_PAUSE = 3


def _iso(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else ("" if v is None else str(v))


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    for k in ("last_sync_at", "created_at", "updated_at", "started_at", "finished_at", "fetched_at"):
        if k in d:
            d[k] = _iso(d[k])
    for k in ("config", "cursor", "counts", "pii_counts"):
        if k in d and isinstance(d[k], str):
            d[k] = json.loads(d[k] or "{}")
    return d


def validate_schedule(schedule: str) -> str:
    s = (schedule or "manual").strip().lower()
    m = _SCHEDULE.match(s)
    if not m or (m.group(2) and not 15 <= int(m.group(2)) <= 10080):
        raise ValidationError("schedule must be 'manual' or 'every:N' minutes (15–10080)")
    return s


class ConnectorsMixin:
    # --- connectors ---------------------------------------------------------------

    def create_connector(
        self, *, name: str, kind: str, project: str, config: dict | None = None, secret_ref: str = "",
        schedule: str = "manual", rate_per_min: int = 60, max_items: int = 200, actor: User | None = None,
    ) -> dict[str, Any]:
        from central_brain.capabilities.connectors.base import validate_secret_ref
        from central_brain.capabilities.connectors.folder import make_adapter

        if actor is not None and not actor.is_org_admin:
            raise ForbiddenError("Forbidden: only admins create connectors")
        name = (name or "").strip()
        if not _NAME.match(name):
            raise ValidationError("name: letters, digits, space . _ - (max 80)")
        if kind not in CONNECTOR_KINDS:
            raise ValidationError(f"kind must be one of {', '.join(CONNECTOR_KINDS)}")
        project = validate_project(project)
        if self.get_project_by_name(project) is None:
            raise ValidationError(f"Project '{project}' not found")
        cfg = dict(config or {})
        make_adapter(kind, cfg, secret_ref)  # validates config (folder root, repo, folder id)
        if kind in ("github", "gdrive", "gmail") and not (secret_ref or "").strip():
            raise ValidationError("This connector needs secret_ref: a file name in data/secrets/")
        with self.connect() as conn:
            try:
                row = conn.execute(
                    """
                    INSERT INTO connectors (kind, name, project, config, secret_ref, schedule, status,
                                            rate_per_min, max_items, created_by)
                    VALUES (%s, %s, %s, %s::jsonb, %s, %s, 'paused', %s, %s, %s) RETURNING *
                    """,
                    (kind, name, project, json.dumps(cfg), validate_secret_ref(secret_ref),
                     validate_schedule(schedule), int(rate_per_min), int(max_items),
                     actor.id if actor else None),
                ).fetchone()
            except psycopg.errors.UniqueViolation as exc:
                raise ValidationError(f"A connector named '{name}' already exists") from exc
            except psycopg.errors.CheckViolation as exc:
                raise ValidationError("rate (1–10000/min) or max items (1–5000) out of range") from exc
            conn.commit()
        self.write_audit(action="connector.create", user=actor, project=project, target_type="connector",
                         target_id=str(row["id"]), detail={"kind": kind, "name": name})
        return _row(row)

    def get_connector(self, connector_id: int) -> Optional[dict[str, Any]]:
        try:
            with self.connect() as conn:
                row = conn.execute("SELECT * FROM connectors WHERE id = %s", (connector_id,)).fetchone()
        except psycopg.errors.UndefinedTable:
            return None
        return _row(row) if row else None

    def list_connectors(self, user: User | None = None) -> list[dict[str, Any]]:
        try:
            with self.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT c.*,
                      (SELECT COUNT(*) FROM connector_items i WHERE i.connector_id = c.id) AS item_count,
                      (SELECT COUNT(*) FROM connector_items i WHERE i.connector_id = c.id
                         AND i.status = 'drafted') AS drafted_count
                      FROM connectors c ORDER BY LOWER(c.name)
                    """
                ).fetchall()
        except psycopg.errors.UndefinedTable:
            return []
        out = [_row(r) for r in rows]
        if user is not None and not user.is_org_admin:
            out = [c for c in out if self.can_operate_connector(user, c)]
        return out

    def can_operate_connector(self, user: User, connector: dict[str, Any]) -> bool:
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        return self.project_scope(user, connector["project"]) == "admin"

    def set_connector_status(self, connector_id: int, status: str, *, actor: User | None = None) -> None:
        if status not in ("active", "paused"):
            raise ValidationError("status must be active or paused")
        c = self.get_connector(connector_id)
        if c is None:
            raise KeyError(f"Connector {connector_id} not found")
        if actor is not None and not self.can_operate_connector(actor, c):
            raise ForbiddenError("Forbidden: admins or the target space's Project admin")
        with self.connect() as conn:
            conn.execute(
                "UPDATE connectors SET status = %s, updated_at = NOW(), "
                "consecutive_failures = CASE WHEN %s = 'active' THEN 0 ELSE consecutive_failures END "
                "WHERE id = %s",
                (status, status, connector_id),
            )
            conn.commit()
        self.write_audit(action=f"connector.{'resume' if status == 'active' else 'pause'}", user=actor,
                         project=c["project"], target_type="connector", target_id=str(connector_id))

    def delete_connector(self, connector_id: int, *, actor: User | None = None) -> None:
        if actor is not None and not actor.is_org_admin:
            raise ForbiddenError("Forbidden: only admins delete connectors")
        c = self.get_connector(connector_id)
        if c is None:
            raise KeyError(f"Connector {connector_id} not found")
        with self.connect() as conn:
            conn.execute("DELETE FROM connectors WHERE id = %s", (connector_id,))
            conn.commit()
        self.write_audit(action="connector.delete", user=actor, project=c["project"], target_type="connector",
                         target_id=str(connector_id), detail={"name": c["name"]})

    # --- runs -----------------------------------------------------------------------------

    def start_connector_run(self, connector_id: int, trigger: str, user_id: int | None) -> Optional[int]:
        """Insert a running row unless one is already running for this connector."""
        with self.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(4711, %s)", (connector_id,))
            busy = conn.execute(
                "SELECT 1 FROM connector_runs WHERE connector_id = %s AND status = 'running'", (connector_id,)
            ).fetchone()
            if busy:
                conn.rollback()
                return None
            row = conn.execute(
                "INSERT INTO connector_runs (connector_id, trigger, started_by) VALUES (%s, %s, %s) RETURNING id",
                (connector_id, trigger, user_id),
            ).fetchone()
            conn.commit()
        return int(row["id"])

    def finish_connector_run(self, run_id: int, status: str, counts: dict[str, int], error: str = "") -> None:
        with self.connect() as conn:
            row = conn.execute(
                "UPDATE connector_runs SET status = %s, counts = %s::jsonb, error = %s, finished_at = NOW() "
                "WHERE id = %s RETURNING connector_id",
                (status, json.dumps(counts), (error or "")[:500], run_id),
            ).fetchone()
            cid = row["connector_id"]
            if status == "error":
                conn.execute(
                    """
                    UPDATE connectors SET consecutive_failures = consecutive_failures + 1, last_error = %s,
                           status = CASE WHEN consecutive_failures + 1 >= %s THEN 'paused' ELSE status END,
                           updated_at = NOW()
                     WHERE id = %s
                    """,
                    ((error or "")[:500], FAILURES_BEFORE_PAUSE, cid),
                )
            else:
                conn.execute(
                    "UPDATE connectors SET consecutive_failures = 0, last_error = '', last_sync_at = NOW(), "
                    "updated_at = NOW() WHERE id = %s",
                    (cid,),
                )
            conn.commit()

    def interrupt_stale_connector_runs(self) -> int:
        try:
            with self.connect() as conn:
                n = conn.execute(
                    "UPDATE connector_runs SET status = 'interrupted', finished_at = NOW(), "
                    "error = 'app restarted during the run' WHERE status = 'running'"
                ).rowcount
                conn.commit()
        except psycopg.errors.UndefinedTable:
            return 0
        return int(n or 0)

    def list_connector_runs(self, connector_id: int, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM connector_runs WHERE connector_id = %s ORDER BY id DESC LIMIT %s",
                (connector_id, limit),
            ).fetchall()
        return [_row(r) for r in rows]

    def save_connector_cursor(self, connector_id: int, cursor: dict[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE connectors SET cursor = %s::jsonb WHERE id = %s", (json.dumps(cursor), connector_id))
            conn.commit()

    def due_connectors(self) -> list[dict[str, Any]]:
        try:
            with self.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM connectors
                     WHERE status = 'active' AND schedule LIKE 'every:%%'
                       AND (last_sync_at IS NULL OR last_sync_at <
                            NOW() - make_interval(mins => split_part(schedule, ':', 2)::int))
                    """
                ).fetchall()
        except psycopg.errors.UndefinedTable:
            return []
        return [_row(r) for r in rows]

    # --- items ----------------------------------------------------------------------------

    def connector_known_versions(self, connector_id: int) -> dict[str, str]:
        """external_id -> latest processed version (any status except error)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT ON (external_id) external_id, version FROM connector_items
                 WHERE connector_id = %s AND status <> 'error'
                 ORDER BY external_id, fetched_at DESC, id DESC
                """,
                (connector_id,),
            ).fetchall()
        return {r["external_id"]: r["version"] for r in rows}

    def connector_sha_seen(self, connector_id: int, sha: str) -> bool:
        with self.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM connector_items WHERE connector_id = %s AND content_sha256 = %s "
                "AND status NOT IN ('error', 'rejected', 'deleted') LIMIT 1",
                (connector_id, sha),
            ).fetchone() is not None

    def previous_chunk_memory(self, connector_id: int, external_id: str, version: str, chunk_index: int) -> Optional[int]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT memory_id FROM connector_items
                 WHERE connector_id = %s AND external_id = %s AND version <> %s AND chunk_index = %s
                   AND memory_id IS NOT NULL
                 ORDER BY fetched_at DESC, id DESC LIMIT 1
                """,
                (connector_id, external_id, version, chunk_index),
            ).fetchone()
        return int(row["memory_id"]) if row else None

    def record_connector_item(self, **kw: Any) -> int:
        cols = ["connector_id", "external_id", "version", "chunk_index", "title", "url", "content_sha256",
                "status", "untrusted", "draft_id", "memory_id", "reject_reason", "pii_counts", "run_id"]
        vals = [kw.get(c) for c in cols]
        vals[cols.index("pii_counts")] = json.dumps(kw.get("pii_counts") or {})
        vals[cols.index("untrusted")] = bool(kw.get("untrusted"))
        vals[cols.index("chunk_index")] = int(kw.get("chunk_index") or 0)
        for c in ("title", "url", "content_sha256", "reject_reason"):
            vals[cols.index(c)] = (kw.get(c) or "")[:500]
        with self.connect() as conn:
            row = conn.execute(
                f"""
                INSERT INTO connector_items ({', '.join(cols)})
                VALUES ({', '.join(['%s'] * (len(cols) - 1))}, %s)
                ON CONFLICT (connector_id, external_id, version, chunk_index) DO UPDATE
                   SET status = EXCLUDED.status, content_sha256 = EXCLUDED.content_sha256,
                       draft_id = EXCLUDED.draft_id, memory_id = EXCLUDED.memory_id,
                       reject_reason = EXCLUDED.reject_reason, pii_counts = EXCLUDED.pii_counts,
                       untrusted = EXCLUDED.untrusted, run_id = EXCLUDED.run_id, fetched_at = NOW()
                RETURNING id
                """,  # noqa: S608 - fixed column list
                vals,
            ).fetchone()
            if kw.get("memory_id") and kw.get("status") == "near_duplicate":
                conn.execute(
                    "INSERT INTO memory_sources (memory_id, connector_item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (kw["memory_id"], row["id"]),
                )
            conn.commit()
        return int(row["id"])

    def list_connector_items(self, connector_id: int, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM connector_items WHERE connector_id = %s ORDER BY id DESC LIMIT %s",
                (connector_id, limit),
            ).fetchall()
        return [_row(r) for r in rows]

    def mark_deleted_at_source(self, connector_id: int, present_ids: set[str], run_id: int) -> int:
        """Items gone from the source: mark deleted; their memories become stale (valid_until)."""
        from central_brain.db.util import utc_now

        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, external_id, memory_id FROM connector_items WHERE connector_id = %s AND status <> 'deleted'",
                (connector_id,),
            ).fetchall()
            gone = [r for r in rows if r["external_id"] not in present_ids]
            for r in gone:
                conn.execute("UPDATE connector_items SET status = 'deleted', run_id = %s WHERE id = %s", (run_id, r["id"]))
                if r["memory_id"]:
                    conn.execute(
                        "UPDATE memories SET valid_until = %s WHERE id = %s AND valid_until IS NULL",
                        (utc_now(), r["memory_id"]),
                    )
            conn.commit()
        return len({r["external_id"] for r in gone})

    # --- provenance -------------------------------------------------------------------------

    def connector_draft_confirmed(self, draft_id: int, memory_id: int | None) -> None:
        """Hook from confirm_draft: link the memory to its source item and add evidence."""
        if not memory_id:
            return
        try:
            with self.connect() as conn:
                item = conn.execute(
                    """
                    SELECT i.*, c.name AS connector_name, c.kind FROM connector_items i
                      JOIN connectors c ON c.id = i.connector_id WHERE i.draft_id = %s LIMIT 1
                    """,
                    (draft_id,),
                ).fetchone()
                if item is None:
                    return
                conn.execute("UPDATE connector_items SET status = 'confirmed', memory_id = %s WHERE id = %s",
                             (memory_id, item["id"]))
                conn.execute(
                    "INSERT INTO memory_sources (memory_id, connector_item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (memory_id, item["id"]),
                )
                ev = [{"kind": "source_doc",
                       "ref": f"{item['connector_name']}:{item['external_id']}@{item['version']}"[:500],
                       "excerpt": f"{item['title']} (chunk {item['chunk_index'] + 1})"[:1000],
                       "added_at": _iso(item["fetched_at"])}]
                conn.execute(
                    "UPDATE memories SET evidence = COALESCE(evidence, '[]'::jsonb) || %s::jsonb WHERE id = %s",
                    (json.dumps(ev), memory_id),
                )
                conn.commit()
        except psycopg.errors.UndefinedTable:
            return

    def memory_source_info(self, memory_id: int) -> list[dict[str, Any]]:
        try:
            with self.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT c.name AS connector, c.kind, i.title, i.url, i.version, i.fetched_at, i.status
                      FROM memory_sources s JOIN connector_items i ON i.id = s.connector_item_id
                      JOIN connectors c ON c.id = i.connector_id
                     WHERE s.memory_id = %s ORDER BY i.fetched_at DESC LIMIT 5
                    """,
                    (memory_id,),
                ).fetchall()
        except psycopg.errors.UndefinedTable:
            return []
        return [_row(r) for r in rows]
