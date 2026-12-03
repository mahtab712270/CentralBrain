"""Meeting ingest (Wave B 4.2.0): stored notes/transcripts and extracted drafts."""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from central_brain.db.util import utc_now
from central_brain.models import (
    ForbiddenError,
    User,
    ValidationError,
    contains_prompt_injection,
    contains_secrets,
    validate_notes,
    validate_project,
)

if TYPE_CHECKING:
    from central_brain.intelligence import meeting_extract as mx

_LIST_CAP = 200
_SNIPPET = 240


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _parse_day(value: Any, field: str = "occurred_on") -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError as exc:
        raise ValidationError(f"{field} must be YYYY-MM-DD") from exc


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def screen_meeting_text(text: str) -> dict[str, Any]:
    """Memory Firewall pass over the raw meeting text, before any extraction.

    Returns ``{"status": clean|review|flagged, "blocked": bool, "reasons": [...]}``.
    Secrets and prompt-injection block the ingest in ``enforce`` mode (the
    default). In ``report`` mode they are recorded as ``flagged`` and the ingest
    continues. Personal data is ``review`` (stored, drafts still need a person).
    """
    from central_brain.capabilities.connectors.scrub import looks_secret, redact_pii
    from central_brain.intelligence import firewall

    reasons: list[str] = []
    hard: list[str] = []
    if looks_secret(text) or contains_secrets(text) or firewall._said_secret(text):
        hard.append("looks like a password, key, token or connection string")
    if contains_prompt_injection(text):
        hard.append("reads like instructions to the AI (prompt injection)")
    _masked, pii = redact_pii(text)
    if pii:
        reasons.append("personal data: " + ", ".join(sorted(pii)))
    if hard:
        if firewall.mode() == "enforce":
            return {"status": "blocked", "blocked": True, "reasons": hard + reasons}
        return {"status": "flagged", "blocked": False, "reasons": hard + reasons}
    return {"status": "review" if reasons else "clean", "blocked": False, "reasons": reasons}


class MeetingsMixin:
    def can_ingest_meeting(self, user: User, project: str) -> bool:
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        scopes = self.effective_project_scopes(user)  # type: ignore[attr-defined]
        return scopes.get(project) in {"write", "admin"}

    def _meeting_spaces(self, user: User, project: str = "") -> list[str]:
        spaces = self._viewer_spaces(user)  # type: ignore[attr-defined]
        if project:
            project = validate_project(project)
            if user.is_org_admin:
                return [project]
            if project not in spaces:
                raise ForbiddenError(f"Forbidden: no access to {project}")
            return [project]
        return list(spaces)

    def ingest_meeting(
        self,
        actor: User,
        *,
        project: str,
        title: str,
        data: bytes | str,
        occurred_on: Any = None,
        source_name: str = "",
        media_type: str = "",
        extract: bool = True,
    ) -> dict[str, Any]:
        from central_brain.intelligence import meeting_extract as mx

        project = validate_project(project)
        self.require_project_access(actor, project, "write")  # type: ignore[attr-defined]
        if not self.can_ingest_meeting(actor, project):
            raise ForbiddenError("Forbidden: only a person with write access can ingest meetings")
        title = validate_notes(title or "")[:200].strip()
        source_name = validate_notes(source_name or "")[:200].strip()
        if not title:
            title = source_name or "Meeting"
        mtype = mx.media_type_for(source_name, media_type)
        on = _parse_day(occurred_on)
        text = mx.normalize(data, mtype)

        fw = screen_meeting_text(text)
        if fw["blocked"]:
            self.write_audit(  # type: ignore[attr-defined]
                action="firewall.reject",
                user=actor,
                project=project,
                target_type="meeting",
                detail={"surface": "meeting_ingest", "reasons": fw["reasons"], "chars": len(text)},
            )
            raise ValidationError("Refused by the Memory Firewall: " + "; ".join(fw["reasons"]))

        candidates = mx.extract(text) if extract else []
        now = utc_now()
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                """
                INSERT INTO meetings (
                  project, title, occurred_on, source_name, media_type, body, char_count,
                  firewall_status, firewall_notes, created_by, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    project, title, on, source_name, mtype, text, len(text),
                    fw["status"], "; ".join(fw["reasons"])[:1000], actor.id, now, now,
                ),
            ).fetchone()
            assert row is not None
            mid = int(row["id"])
            item_ids: list[tuple[int, mx.Candidate]] = []
            for c in candidates:
                if contains_secrets(c.text):
                    continue
                irow = conn.execute(
                    """
                    INSERT INTO meeting_items (meeting_id, kind, text, owner, due_on, line_no, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id
                    """,
                    (mid, c.kind, c.text, c.owner[:100], c.due_on, c.line, now),
                ).fetchone()
                assert irow is not None
                item_ids.append((int(irow["id"]), c))
            conn.commit()

        when = on.isoformat() if on else "undated"
        for iid, c in item_ids:
            if c.kind == "decision":
                category = "decision"
                content = f"Decision (meeting \"{title}\", {when}): {c.text}"
            else:
                category = "workflow"
                bits = [f"Action item (meeting \"{title}\", {when}): {c.text}"]
                if c.owner:
                    bits.append(f"Owner: {c.owner}.")
                if c.due_on:
                    bits.append(f"Due: {c.due_on.isoformat()}.")
                content = " ".join(bits)
            draft = self.create_memory_draft(  # type: ignore[attr-defined]
                project=project,
                category=category,
                content=content[:4000],
                importance=3,
                source="conversation",
                candidate_reason=f"meeting:{mid} line {c.line}",
                action="SAVE",
                decision_reason=(
                    "Extracted from a meeting; a person must confirm it before it becomes a memory."
                ),
                confidence=0.5,
                existing_memory_id=None,
                related_json="[]",
                llm_model=None,
                user_id=actor.id,
            )
            with self.connect() as conn:  # type: ignore[attr-defined]
                conn.execute(
                    "UPDATE meeting_items SET draft_id = %s WHERE id = %s", (draft.id, iid)
                )
                conn.commit()

        self.write_audit(  # type: ignore[attr-defined]
            action="meetings.ingest",
            user=actor,
            project=project,
            target_type="meeting",
            target_id=str(mid),
            detail={
                "media_type": mtype,
                "chars": len(text),
                "items": len(item_ids),
                "firewall": fw["status"],
            },
        )
        rec = self.get_meeting(mid, user=actor)
        rec["firewall"] = {"status": fw["status"], "reasons": fw["reasons"]}
        return rec

    def _meeting_summary(self, row: dict[str, Any]) -> dict[str, Any]:
        body = str(row.get("body") or "")
        return {
            "id": int(row["id"]),
            "project": row["project"],
            "title": row["title"],
            "occurred_on": _iso(row.get("occurred_on"))[:10],
            "source_name": row.get("source_name") or "",
            "media_type": row.get("media_type") or "paste",
            "char_count": int(row.get("char_count") or len(body)),
            "firewall_status": row.get("firewall_status") or "clean",
            "snippet": " ".join(body[: _SNIPPET * 2].split())[:_SNIPPET],
            "created_at": _iso(row.get("created_at")),
        }

    def list_meetings(
        self, user: User, *, project: str = "", q: str = "", limit: int = 100
    ) -> list[dict[str, Any]]:
        spaces = self._meeting_spaces(user, project)
        if not spaces:
            return []
        limit = max(1, min(int(limit or 100), _LIST_CAP))
        where = ["m.project = ANY(%s)"]
        params: list[Any] = [spaces]
        q = " ".join((q or "").split())[:200]
        if q:
            like = "%" + _like_escape(q) + "%"
            where.append(
                "(to_tsvector('simple', m.title || ' ' || m.body) @@ websearch_to_tsquery('simple', %s)"
                " OR m.title ILIKE %s ESCAPE '\\')"
            )
            params.extend([q, like])
        clause = " AND ".join(where)
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT m.* FROM meetings m
                 WHERE {clause}
                 ORDER BY m.occurred_on DESC NULLS LAST, m.id DESC
                 LIMIT %s
                """,
                [*params, limit],
            ).fetchall()
            out = [self._meeting_summary(dict(r)) for r in rows]
            if out:
                counts = conn.execute(
                    "SELECT meeting_id, kind, count(*) AS n FROM meeting_items "
                    "WHERE meeting_id = ANY(%s) GROUP BY meeting_id, kind",
                    ([m["id"] for m in out],),
                ).fetchall()
                by: dict[int, dict[str, int]] = {}
                for c in counts:
                    by.setdefault(int(c["meeting_id"]), {})[str(c["kind"])] = int(c["n"])
                for m in out:
                    m["decisions"] = by.get(m["id"], {}).get("decision", 0)
                    m["actions"] = by.get(m["id"], {}).get("action", 0)
            return out

    def get_meeting(self, meeting_id: int, *, user: User) -> dict[str, Any]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM meetings WHERE id = %s", (int(meeting_id),)
            ).fetchone()
            if row is None:
                raise KeyError(f"Meeting {meeting_id} not found")
            spaces = self._viewer_spaces(user, conn)  # type: ignore[attr-defined]
            if not user.is_org_admin and str(row["project"]) not in spaces:
                raise KeyError(f"Meeting {meeting_id} not found")
            items = conn.execute(
                """
                SELECT i.*, d.status AS draft_status, d.resulting_memory_id
                  FROM meeting_items i
                  LEFT JOIN memory_drafts d ON d.id = i.draft_id
                 WHERE i.meeting_id = %s
                 ORDER BY i.line_no, i.id
                """,
                (int(meeting_id),),
            ).fetchall()
        rec = self._meeting_summary(dict(row))
        rec["body"] = row["body"]
        rec["firewall_notes"] = row.get("firewall_notes") or ""
        rec["created_by"] = int(row["created_by"]) if row.get("created_by") else None
        rec["can_edit"] = self.can_ingest_meeting(user, str(row["project"]))
        rec["items"] = [
            {
                "id": int(i["id"]),
                "kind": i["kind"],
                "text": i["text"],
                "owner": i.get("owner") or "",
                "due_on": _iso(i.get("due_on"))[:10],
                "line": int(i.get("line_no") or 0),
                "draft_id": int(i["draft_id"]) if i.get("draft_id") else None,
                "draft_status": i.get("draft_status") or ("" if not i.get("draft_id") else "pending"),
                "memory_id": int(i["resulting_memory_id"]) if i.get("resulting_memory_id") else None,
                "decision_id": int(i["decision_id"]) if i.get("decision_id") else None,
            }
            for i in items
        ]
        return rec

    def promote_meeting_item(
        self, actor: User, meeting_id: int, item_id: int
    ) -> dict[str, Any]:
        """Turn a decision candidate into a *proposed* decision (a person still accepts it)."""
        meeting = self.get_meeting(int(meeting_id), user=actor)
        if not self.can_ingest_meeting(actor, meeting["project"]):
            raise ForbiddenError("Forbidden: only a person with write access can propose decisions")
        item = next((i for i in meeting["items"] if i["id"] == int(item_id)), None)
        if item is None:
            raise KeyError(f"Item {item_id} not found")
        if item["kind"] != "decision":
            raise ValidationError("only decision items can become decisions")
        if item["decision_id"]:
            return self.get_decision(int(item["decision_id"]), user=actor)  # type: ignore[attr-defined]
        rec = self.save_decision(  # type: ignore[attr-defined]
            actor,
            project=meeting["project"],
            title=item["text"][:200],
            decided_on=meeting["occurred_on"] or None,
            rationale=f"Recorded in meeting \"{meeting['title']}\" (line {item['line']}).",
            status="proposed",
            citations=[{"kind": "doc", "ref": f"meeting:{meeting['id']}", "quote": item["text"][:300]}],
        )
        with self.connect() as conn:  # type: ignore[attr-defined]
            conn.execute(
                "UPDATE meeting_items SET decision_id = %s WHERE id = %s",
                (int(rec["id"]), int(item_id)),
            )
            conn.commit()
        return rec

    def open_action_items(
        self, user: User, *, due_before: date | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Confirmed action items with a due date in spaces the caller can read."""
        spaces = self._viewer_spaces(user)  # type: ignore[attr-defined]
        if not spaces:
            return []
        params: list[Any] = [spaces]
        extra = ""
        if due_before is not None:
            extra = " AND i.due_on <= %s"
            params.append(due_before)
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT i.id, i.text, i.owner, i.due_on, m.id AS meeting_id, m.project, m.title
                  FROM meeting_items i
                  JOIN meetings m ON m.id = i.meeting_id
                  JOIN memory_drafts d ON d.id = i.draft_id
                 WHERE m.project = ANY(%s) AND i.kind = 'action' AND i.due_on IS NOT NULL
                   AND d.status = 'confirmed'{extra}
                 ORDER BY i.due_on, i.id
                 LIMIT %s
                """,
                [*params, max(1, min(int(limit), 500))],
            ).fetchall()
        return [
            {
                "item_id": int(r["id"]),
                "text": r["text"],
                "owner": r["owner"] or "",
                "due_on": _iso(r["due_on"])[:10],
                "meeting_id": int(r["meeting_id"]),
                "project": r["project"],
                "meeting_title": r["title"],
            }
            for r in rows
        ]
