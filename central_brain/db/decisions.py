"""Decision log (Wave B 4.1.0): first-class decisions and citations."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from psycopg.errors import UndefinedTable

from central_brain.db.util import utc_now
from central_brain.models import (
    ForbiddenError,
    User,
    ValidationError,
    validate_notes,
    validate_project,
)

STATUSES = ("proposed", "accepted", "superseded", "deprecated")
CITATION_KINDS = ("memory", "code", "doc", "url", "playbook")
_LIST_CAP = 200
# Statuses that grounded answers may cite.
_CITEABLE = ("accepted",)


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValidationError("decided_on must be YYYY-MM-DD") from exc


class DecisionsMixin:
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

    def can_edit_decision(self, user: User, project: str) -> bool:
        if user.is_service:
            return False
        if user.is_org_admin:
            return True
        scopes = self.effective_project_scopes(user)  # type: ignore[attr-defined]
        return scopes.get(project) in {"write", "admin"}

    def _require_space(self, user: User, project: str, scope: str = "read") -> str:
        project = validate_project(project)
        self.require_project_access(user, project, scope)  # type: ignore[attr-defined]
        return project

    def _visible_spaces_or_forbid(self, user: User, project: str = "") -> list[str]:
        spaces = self._viewer_spaces(user)
        if project:
            project = validate_project(project)
            if user.is_org_admin:
                return [project]
            if project not in spaces:
                raise ForbiddenError(f"Forbidden: no access to {project}")
            return [project]
        return spaces

    def _parse_citations(self, citations: Any) -> list[dict[str, str]]:
        if citations is None:
            return []
        if isinstance(citations, str):
            items: list[dict[str, str]] = []
            for part in citations.split(";"):
                part = part.strip()
                if not part:
                    continue
                bits = [b.strip() for b in part.split("|")]
                kind = bits[0] if bits else ""
                ref = bits[1] if len(bits) > 1 else ""
                quote = bits[2] if len(bits) > 2 else ""
                items.append({"kind": kind, "ref": ref, "quote": quote})
            citations = items
        out: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in citations:
            if not isinstance(item, dict):
                raise ValidationError("each citation must be an object")
            kind = (str(item.get("kind") or "")).strip().lower()
            if kind not in CITATION_KINDS:
                raise ValidationError(
                    "citation kind must be memory, code, doc, url, or playbook"
                )
            ref = (str(item.get("ref") or "")).strip()
            if not ref:
                raise ValidationError("citation ref is required")
            quote = validate_notes(str(item.get("quote") or ""))[:500]
            key = (kind, ref)
            if key in seen:
                continue
            seen.add(key)
            out.append({"kind": kind, "ref": ref[:500], "quote": quote})
        return out

    def _filter_citations(
        self, conn: Any, citations: list[dict[str, Any]], user: User, spaces: list[str]
    ) -> list[dict[str, Any]]:
        """Drop citations whose target the caller may not read."""
        kept: list[dict[str, Any]] = []
        for c in citations:
            kind = c.get("kind")
            ref = str(c.get("ref") or "")
            if kind == "memory":
                try:
                    mid = int(ref.replace("M-", "").replace("memory:", "").strip())
                except ValueError:
                    continue
                row = conn.execute(
                    "SELECT id, project FROM memories WHERE id = %s AND status = 'active'",
                    (mid,),
                ).fetchone()
                if row is None or str(row["project"]) not in spaces:
                    continue
                kept.append({**c, "ref": str(mid), "space": row["project"]})
            elif kind == "code":
                raw = ref.replace("C-", "").strip()
                try:
                    eid = int(raw)
                except ValueError:
                    continue
                row = conn.execute(
                    "SELECT id, project FROM code_entities "
                    "WHERE id = %s AND removed_at IS NULL",
                    (eid,),
                ).fetchone()
                if row is None or str(row["project"]) not in spaces:
                    continue
                kept.append({**c, "ref": f"C-{eid}", "space": row["project"]})
            else:
                # doc / url / playbook: visible if the decision itself is visible
                kept.append(dict(c))
        return kept

    def _attach_decision(self, conn: Any, row: dict[str, Any], user: User) -> dict[str, Any]:
        did = int(row["id"])
        spaces = self._viewer_spaces(user, conn)
        cites = conn.execute(
            """
            SELECT id, kind, ref, quote
              FROM decision_citations
             WHERE decision_id = %s
             ORDER BY id
            """,
            (did,),
        ).fetchall()
        citations = self._filter_citations(conn, [dict(c) for c in cites], user, spaces)
        decided_name = ""
        decided_by = int(row["decided_by"]) if row.get("decided_by") else None
        if decided_by:
            prow = conn.execute(
                "SELECT id, display_name FROM people WHERE id = %s", (decided_by,)
            ).fetchone()
            if prow:
                # Only expose the name when the person would be visible, else keep the id hidden.
                try:
                    self.get_person(decided_by, user=user)  # type: ignore[attr-defined]
                    decided_name = str(prow["display_name"])
                except (KeyError, Exception):
                    decided_by = None
                    decided_name = ""
        project = str(row["project"])
        return {
            "id": did,
            "project": project,
            "title": row["title"],
            "decided_on": _iso(row.get("decided_on"))[:10],
            "rationale": row.get("rationale") or "",
            "decided_by": decided_by,
            "decided_by_name": decided_name,
            "status": row.get("status") or "proposed",
            "supersedes_id": int(row["supersedes_id"]) if row.get("supersedes_id") else None,
            "created_by": int(row["created_by"]) if row.get("created_by") else None,
            "created_at": _iso(row.get("created_at")),
            "updated_at": _iso(row.get("updated_at")),
            "citations": citations,
            "can_edit": self.can_edit_decision(user, project),
        }

    def list_decisions(
        self,
        user: User,
        *,
        project: str = "",
        q: str = "",
        status: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        spaces = self._visible_spaces_or_forbid(user, project)
        if not spaces:
            return []
        limit = max(1, min(int(limit or 100), _LIST_CAP))
        where = ["d.project = ANY(%s)"]
        params: list[Any] = [spaces]
        q = (q or "").strip()
        if q:
            like = "%" + _like_escape(q) + "%"
            where.append(
                "(d.title ILIKE %s ESCAPE '\\' OR d.rationale ILIKE %s ESCAPE '\\')"
            )
            params.extend([like, like])
        if status:
            if status not in STATUSES:
                raise ValidationError(
                    "status must be proposed, accepted, superseded, or deprecated"
                )
            where.append("d.status = %s")
            params.append(status)
        clause = " AND ".join(where)
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT d.* FROM decisions d
                 WHERE {clause}
                 ORDER BY d.decided_on DESC NULLS LAST, d.id DESC
                 LIMIT %s
                """,
                [*params, limit],
            ).fetchall()
            return [self._attach_decision(conn, dict(r), user) for r in rows]

    def get_decision(self, decision_id: int, *, user: User) -> dict[str, Any]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT * FROM decisions WHERE id = %s", (int(decision_id),)
            ).fetchone()
            if row is None:
                raise KeyError(f"Decision {decision_id} not found")
            spaces = self._viewer_spaces(user, conn)
            if not user.is_org_admin and str(row["project"]) not in spaces:
                raise KeyError(f"Decision {decision_id} not found")
            return self._attach_decision(conn, dict(row), user)

    def save_decision(
        self,
        actor: User,
        *,
        decision_id: int | None = None,
        project: str = "",
        title: str = "",
        decided_on: Any = None,
        rationale: str = "",
        decided_by: int | None | str = None,
        status: str = "proposed",
        supersedes_id: int | None | str = None,
        citations: Any = None,
        replace_citations: bool = True,
    ) -> dict[str, Any]:
        existing: dict[str, Any] | None = None
        if decision_id is not None:
            existing = self.get_decision(int(decision_id), user=actor)
            project = project or existing["project"]
        if not project:
            raise ValidationError("project is required")
        project = self._require_space(actor, project, "write")
        if not self.can_edit_decision(actor, project):
            raise ForbiddenError(
                "Forbidden: only a space writer or org admin can edit decisions"
            )

        title = validate_notes(title)[:200]
        if not title:
            raise ValidationError("title is required")
        rationale = validate_notes(rationale)[:8000]
        status = (status or "proposed").strip().lower() or "proposed"
        if status not in STATUSES:
            raise ValidationError(
                "status must be proposed, accepted, superseded, or deprecated"
            )
        on = _parse_date(decided_on)
        parsed_cites = self._parse_citations(citations) if citations is not None else None

        sid: int | None = None
        if supersedes_id not in (None, ""):
            try:
                sid = int(supersedes_id)  # type: ignore[arg-type]
            except (TypeError, ValueError) as exc:
                raise ValidationError("supersedes_id must be an integer") from exc
            if existing and sid == int(existing["id"]):
                raise ValidationError("a decision cannot supersede itself")

        by: int | None = None
        if decided_by not in (None, ""):
            try:
                by = int(decided_by)  # type: ignore[arg-type]
            except (TypeError, ValueError) as exc:
                raise ValidationError("decided_by must be a person id") from exc

        now = utc_now()
        with self.connect() as conn:  # type: ignore[attr-defined]
            if by is not None:
                prow = conn.execute(
                    "SELECT id FROM people WHERE id = %s", (by,)
                ).fetchone()
                if prow is None:
                    raise ValidationError(f"Person {by} not found")
            if sid is not None:
                srow = conn.execute(
                    "SELECT id, project FROM decisions WHERE id = %s", (sid,)
                ).fetchone()
                if srow is None:
                    raise ValidationError(f"Decision {sid} not found")
                if str(srow["project"]) != project:
                    raise ValidationError("superseded decision must be in the same space")
            if existing:
                conn.execute(
                    """
                    UPDATE decisions
                       SET project = %s, title = %s, decided_on = %s, rationale = %s,
                           decided_by = %s, status = %s, supersedes_id = %s, updated_at = %s
                     WHERE id = %s
                    """,
                    (
                        project,
                        title,
                        on,
                        rationale,
                        by,
                        status,
                        sid,
                        now,
                        int(existing["id"]),
                    ),
                )
                did = int(existing["id"])
            else:
                row = conn.execute(
                    """
                    INSERT INTO decisions (
                      project, title, decided_on, rationale, decided_by, status,
                      supersedes_id, created_by, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (project, title, on, rationale, by, status, sid, actor.id, now, now),
                ).fetchone()
                assert row is not None
                did = int(row["id"])
            if sid is not None and status in {"accepted", "superseded"}:
                conn.execute(
                    """
                    UPDATE decisions
                       SET status = 'superseded', updated_at = %s
                     WHERE id = %s AND status IS DISTINCT FROM 'superseded'
                    """,
                    (now, sid),
                )
            if replace_citations and parsed_cites is not None:
                conn.execute(
                    "DELETE FROM decision_citations WHERE decision_id = %s", (did,)
                )
                for item in parsed_cites:
                    conn.execute(
                        """
                        INSERT INTO decision_citations (decision_id, kind, ref, quote)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (did, item["kind"], item["ref"], item["quote"]),
                    )
            conn.commit()

        self.write_audit(  # type: ignore[attr-defined]
            action="decisions.update" if existing else "decisions.create",
            user=actor,
            project=project,
            target_type="decision",
            target_id=str(did),
            detail={"title": title, "status": status},
        )
        return self.get_decision(did, user=actor)

    def decisions_for_question(
        self,
        question: str,
        *,
        user: User,
        memory_ids: list[int] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Accepted decisions related to a question or to retrieved memories.

        Best-effort: never raises. Used by company_ask as extra citations, not as
        a replacement for the memory answer or the "I don't know" path.
        """
        try:
            spaces = self._viewer_spaces(user)
            if not spaces:
                return []
            q = " ".join((question or "").split())
            limit = max(1, min(int(limit or 5), 10))
            memory_ids = [int(x) for x in (memory_ids or []) if x]
            with self.connect() as conn:  # type: ignore[attr-defined]
                ids: list[int] = []
                if q:
                    like = "%" + _like_escape(q) + "%"
                    rows = conn.execute(
                        """
                        SELECT d.id FROM decisions d
                         WHERE d.project = ANY(%s) AND d.status = ANY(%s)
                           AND (d.title ILIKE %s ESCAPE '\\'
                                OR d.rationale ILIKE %s ESCAPE '\\')
                         ORDER BY d.decided_on DESC NULLS LAST, d.id DESC
                         LIMIT %s
                        """,
                        (spaces, list(_CITEABLE), like, like, limit),
                    ).fetchall()
                    ids.extend(int(r["id"]) for r in rows)
                if memory_ids:
                    refs = [str(i) for i in memory_ids] + [f"M-{i}" for i in memory_ids]
                    rows = conn.execute(
                        """
                        SELECT DISTINCT d.id FROM decisions d
                          JOIN decision_citations c ON c.decision_id = d.id
                         WHERE d.project = ANY(%s) AND d.status = ANY(%s)
                           AND c.kind = 'memory' AND c.ref = ANY(%s)
                         ORDER BY d.id DESC
                         LIMIT %s
                        """,
                        (spaces, list(_CITEABLE), refs, limit),
                    ).fetchall()
                    ids.extend(int(r["id"]) for r in rows)
                # unique, preserve order
                seen: set[int] = set()
                out: list[dict[str, Any]] = []
                for did in ids:
                    if did in seen:
                        continue
                    seen.add(did)
                    row = conn.execute(
                        "SELECT * FROM decisions WHERE id = %s", (did,)
                    ).fetchone()
                    if row is None:
                        continue
                    rec = self._attach_decision(conn, dict(row), user)
                    out.append(
                        {
                            "decision_id": rec["id"],
                            "space": rec["project"],
                            "title": rec["title"],
                            "status": rec["status"],
                            "decided_on": rec["decided_on"],
                            "rationale_lead": (rec["rationale"] or "")[:280],
                        }
                    )
                    if len(out) >= limit:
                        break
                return out
        except (UndefinedTable, Exception):
            return []
