"""Memory-draft repository methods mixed into the Database facade."""

from __future__ import annotations

from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import (
    MemoryDraft,
    User,
    ValidationError,
    validate_project,
)


class DraftsMixin:
    def _row_to_draft(self, row: Any) -> MemoryDraft:
        return MemoryDraft(
            id=int(row["id"]),
            project=row["project"],
            category=row["category"],
            content=row["content"],
            importance=int(row["importance"]),
            source=row["source"],
            candidate_reason=row.get("candidate_reason"),
            action=row["action"],
            decision_reason=row["decision_reason"],
            confidence=float(row["confidence"]) if row.get("confidence") is not None else None,
            existing_memory_id=int(row["existing_memory_id"])
            if row.get("existing_memory_id") is not None
            else None,
            related_json=row.get("related_json") or "[]",
            status=row["status"],
            llm_model=row.get("llm_model"),
            user_id=int(row["user_id"]) if row.get("user_id") is not None else None,
            resulting_memory_id=int(row["resulting_memory_id"])
            if row.get("resulting_memory_id") is not None
            else None,
            created_at=row["created_at"],
            reviewed_at=row.get("reviewed_at"),
            reviewed_by=int(row["reviewed_by"]) if row.get("reviewed_by") is not None else None,
        )

    def create_memory_draft(
        self,
        *,
        project: str,
        category: str,
        content: str,
        importance: int,
        source: str,
        candidate_reason: str | None,
        action: str,
        decision_reason: str,
        confidence: float | None,
        existing_memory_id: int | None,
        related_json: str,
        llm_model: str | None,
        user_id: int | None,
        status: str = "pending",
    ) -> MemoryDraft:
        project = validate_project(project)
        self.check_draft_quota(user_id)  # Phase 11.2 per-bot drafts/day
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO memory_drafts (
                  project, category, content, importance, source, candidate_reason,
                  action, decision_reason, confidence, existing_memory_id, related_json,
                  status, llm_model, user_id, resulting_memory_id, created_at,
                  reviewed_at, reviewed_by
                ) VALUES (
                  %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, %s, NULL, NULL
                )
                RETURNING *
                """,
                (
                    project,
                    category,
                    content,
                    importance,
                    source,
                    candidate_reason,
                    action,
                    decision_reason,
                    confidence,
                    existing_memory_id,
                    related_json or "[]",
                    status,
                    llm_model,
                    user_id,
                    now,
                ),
            ).fetchone()
            conn.commit()
        return self._row_to_draft(row)

    def get_memory_draft(self, draft_id: int, user: User | None = None) -> MemoryDraft | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_drafts WHERE id = %s", (draft_id,)
            ).fetchone()
        if row is None:
            return None
        draft = self._row_to_draft(row)
        if user is not None:
            self.require_project_access(user, draft.project)
        return draft

    def list_memory_drafts(
        self,
        user: User,
        *,
        project: str = "",
        status: str = "pending",
        limit: int = 50,
    ) -> list[MemoryDraft]:
        limit = max(1, min(int(limit), 200))
        clauses = ["1=1"]
        params: list[Any] = []
        status = (status or "pending").strip().lower()
        if status and status != "all":
            clauses.append("status = %s")
            params.append(status)
        project = (project or "").strip()
        if project:
            self.require_project_access(user, project)
            clauses.append("project = %s")
            params.append(validate_project(project))
        else:
            allowed = self.allowed_projects(user)
            if allowed is not None:
                if not allowed:
                    return []
                clauses.append("project = ANY(%s)")
                params.append(list(allowed))
        if status == "pending":
            hidden = self.list_quarantined_bot_ids()  # Phase 11.2: quarantined bots' drafts
            if hidden:
                clauses.append("(user_id IS NULL OR NOT (user_id = ANY(%s)))")
                params.append(hidden)
        params.append(limit)
        sql = f"""
            SELECT * FROM memory_drafts
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC, id DESC
            LIMIT %s
        """
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_draft(r) for r in rows]

    def update_memory_draft_status(
        self,
        draft_id: int,
        *,
        status: str,
        reviewed_by: int | None,
        resulting_memory_id: int | None = None,
    ) -> MemoryDraft:
        if status not in ("pending", "confirmed", "rejected"):
            raise ValidationError(f"Invalid draft status '{status}'")
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memory_drafts
                SET status = %s, reviewed_at = %s, reviewed_by = %s,
                    resulting_memory_id = COALESCE(%s, resulting_memory_id)
                WHERE id = %s
                """,
                (status, now, reviewed_by, resulting_memory_id, draft_id),
            )
            row = conn.execute(
                "SELECT * FROM memory_drafts WHERE id = %s", (draft_id,)
            ).fetchone()
            conn.commit()
        if row is None:
            raise KeyError(f"Draft {draft_id} not found")
        return self._row_to_draft(row)

    # --- Phase 5: usage + memory_links ---------------------------------
