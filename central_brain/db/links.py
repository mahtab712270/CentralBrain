"""Memory-link repository methods mixed into the Database facade."""

from __future__ import annotations

import json
from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import (
    HIGH_IMPACT_LINK_TYPES,
    Memory,
    MemoryDraft,
    MemoryLink,
    User,
    ValidationError,
    validate_link_source,
    validate_link_status,
    validate_memory_link_type,
    validate_project,
)


class LinksMixin:
    def _row_to_link(self, row: Any) -> MemoryLink:
        keys = row.keys() if hasattr(row, "keys") else ()
        return MemoryLink(
            id=row["id"],
            from_memory_id=row["from_memory_id"],
            to_memory_id=row["to_memory_id"],
            relationship=row["relationship"],
            confidence=float(row["confidence"]),
            source=row["source"],
            project=row["project"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            status=(row["status"] if "status" in keys and row["status"] else "active"),
            resolution=row["resolution"] if "resolution" in keys else None,
            resolved_at=row["resolved_at"] if "resolved_at" in keys else None,
            resolved_by=row["resolved_by"] if "resolved_by" in keys else None,
            note=(row["note"] if "note" in keys and row["note"] else ""),
        )

    def get_memory_link(self, link_id: int, *, user: User | None = None) -> MemoryLink:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_links WHERE id = %s", (link_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Link {link_id} not found")
        if user is not None:
            self.require_project_access(user, row["project"])
        return self._row_to_link(row)

    def update_memory_link_status(
        self,
        link_id: int,
        *,
        status: str,
        resolution: str | None = None,
        note: str | None = None,
        user: User | None = None,
    ) -> MemoryLink:
        status = validate_link_status(status)
        link = self.get_memory_link(link_id, user=user)
        now = utc_now()
        resolved = status in ("resolved", "dismissed")
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE memory_links
                SET status = %s, resolution = %s, resolved_at = %s, resolved_by = %s,
                    note = %s, updated_at = %s
                WHERE id = %s
                """,
                (
                    status,
                    resolution if resolved else None,
                    now if resolved else None,
                    (user.id if user is not None else None) if resolved else None,
                    link.note if note is None else note,
                    now,
                    link_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM memory_links WHERE id = %s", (link_id,)
            ).fetchone()
            conn.commit()
        return self._row_to_link(row)

    def conflict_neighbors(self, memory_id: int, limit: int = 8) -> list[tuple[Memory, float]]:
        """Currently valid memories in the same project nearest by embedding (with cosine)."""
        now = utc_now()
        limit = max(1, min(int(limit), 50))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT m.*, 1 - (m.embedding <=> src.embedding) AS conflict_sim
                FROM memories m
                JOIN memories src ON src.id = %s
                WHERE m.project = src.project
                  AND m.id <> src.id
                  AND m.status = 'active'
                  AND (m.valid_from IS NULL OR m.valid_from <= %s)
                  AND (m.valid_until IS NULL OR m.valid_until > %s)
                  AND m.embedding IS NOT NULL
                  AND src.embedding IS NOT NULL
                ORDER BY m.embedding <=> src.embedding
                LIMIT %s
                """,
                (memory_id, now, now, limit),
            ).fetchall()
        return [(self._row_to_memory(r), float(r["conflict_sim"] or 0.0)) for r in rows]

    def conflict_link_between(self, a_id: int, b_id: int) -> MemoryLink | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM memory_links
                WHERE relationship = 'contradicts'
                  AND ((from_memory_id = %s AND to_memory_id = %s)
                       OR (from_memory_id = %s AND to_memory_id = %s))
                ORDER BY id DESC LIMIT 1
                """,
                (a_id, b_id, b_id, a_id),
            ).fetchone()
        return self._row_to_link(row) if row else None

    def open_conflict_links_among(self, memory_ids: list[int]) -> list[MemoryLink]:
        ids = sorted({int(i) for i in memory_ids if i})
        if len(ids) < 2:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_links
                WHERE relationship = 'contradicts' AND status = 'active'
                  AND from_memory_id = ANY(%s) AND to_memory_id = ANY(%s)
                ORDER BY id
                """,
                (ids, ids),
            ).fetchall()
        return [self._row_to_link(r) for r in rows]

    def pending_conflict_drafts(self, older_id: int, newer_id: int | None = None) -> list[MemoryDraft]:
        """Pending SUPERSEDE drafts created by the conflict engine for older_id."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memory_drafts
                WHERE status = 'pending' AND action = 'SUPERSEDE' AND existing_memory_id = %s
                ORDER BY id DESC
                """,
                (older_id,),
            ).fetchall()
        out: list[MemoryDraft] = []
        for r in rows:
            d = self._row_to_draft(r)
            try:
                related = json.loads(d.related_json or "[]")
            except ValueError:
                related = []
            for item in related if isinstance(related, list) else []:
                if isinstance(item, dict) and item.get("role") == "replacement":
                    if newer_id is None or int(item.get("id") or 0) == int(newer_id):
                        out.append(d)
                        break
        return out

    def create_memory_link(
        self,
        *,
        from_memory_id: int,
        to_memory_id: int,
        relationship: str,
        confidence: float = 0.7,
        source: str = "ai_inferred",
        user: User | None = None,
        note: str = "",
    ) -> MemoryLink:
        relationship = validate_memory_link_type(relationship)
        source = validate_link_source(source)
        confidence = float(confidence)
        if confidence < 0 or confidence > 1:
            raise ValidationError("confidence must be between 0 and 1")
        if from_memory_id == to_memory_id:
            raise ValidationError("Self-links are not allowed")
        if relationship in HIGH_IMPACT_LINK_TYPES and confidence < 0.7:
            raise ValidationError(
                f"High-impact relationship '{relationship}' requires confidence >= 0.7"
            )
        a = self.get(int(from_memory_id))
        b = self.get(int(to_memory_id))
        if a is None or b is None:
            raise KeyError("Memory not found for link endpoints")
        if a.project != b.project:
            raise ValidationError("Cross-project relationships are not allowed")
        if user is not None:
            self.require_project_access(user, a.project)
        now = utc_now()
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT * FROM memory_links
                WHERE from_memory_id = %s AND to_memory_id = %s AND relationship = %s
                """,
                (from_memory_id, to_memory_id, relationship),
            ).fetchone()
            if existing:
                raise ValidationError("Duplicate relationship already exists")
            lid = self._insert_returning_id(
                conn,
                """
                INSERT INTO memory_links (
                  from_memory_id, to_memory_id, relationship, confidence,
                  source, project, created_at, updated_at, status, note
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'active', %s)
                """,
                (
                    from_memory_id,
                    to_memory_id,
                    relationship,
                    confidence,
                    source,
                    a.project,
                    now,
                    now,
                    (note or "")[:2000],
                ),
            )
            row = conn.execute(
                "SELECT * FROM memory_links WHERE id = %s", (lid,)
            ).fetchone()
            conn.commit()
        assert row is not None
        return self._row_to_link(row)

    def delete_memory_link(self, link_id: int, *, user: User | None = None) -> None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_links WHERE id = %s", (link_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Link {link_id} not found")
            if user is not None:
                self.require_project_access(user, row["project"])
            conn.execute("DELETE FROM memory_links WHERE id = %s", (link_id,))
            conn.commit()

    def list_memory_links(
        self,
        *,
        memory_id: int = 0,
        project: str = "",
        relationship: str = "",
        user: User | None = None,
        limit: int = 100,
        status: str = "",
        source: str = "",
    ) -> list[MemoryLink]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = %s")
            params.append(validate_link_status(status))
        if source:
            clauses.append("source = %s")
            params.append(validate_link_source(source))
        if memory_id:
            clauses.append("(from_memory_id = %s OR to_memory_id = %s)")
            params.extend([memory_id, memory_id])
        if project:
            project = validate_project(project)
            if user is not None:
                self.require_project_access(user, project)
            clauses.append("project = %s")
            params.append(project)
        elif user is not None:
            allowed = self.allowed_projects(user)
            if allowed is not None:
                if not allowed:
                    return []
                clauses.append("project = ANY(%s)")
                params.append(list(allowed))
        if relationship:
            relationship = validate_memory_link_type(relationship)
            clauses.append("relationship = %s")
            params.append(relationship)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(int(limit), 500)))
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memory_links
                {where}
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [self._row_to_link(r) for r in rows]

    def find_related_memories(
        self,
        memory_id: int,
        *,
        relationships: list[str] | None = None,
        depth: int = 1,
        limit: int = 20,
        user: User | None = None,
    ) -> list[tuple[Memory, MemoryLink]]:
        """Bounded relationship expansion (depth 1–2)."""
        depth = max(1, min(int(depth), 2))
        limit = max(1, min(int(limit), 50))
        root = self.get(int(memory_id))
        if root is None:
            return []
        if user is not None:
            self.require_project_access(user, root.project)
        rel_filter: set[str] | None = None
        if relationships:
            rel_filter = {validate_memory_link_type(r) for r in relationships}

        results: list[tuple[Memory, MemoryLink]] = []
        seen_mem = {root.id}
        frontier = {root.id}
        for _ in range(depth):
            if not frontier or len(results) >= limit:
                break
            next_frontier: set[int] = set()
            for mid in list(frontier):
                links = self.list_memory_links(memory_id=mid, project=root.project, user=user, limit=100)
                for link in links:
                    if rel_filter is not None and link.relationship not in rel_filter:
                        continue
                    if link.status == "dismissed":
                        continue
                    other_id = (
                        link.to_memory_id
                        if link.from_memory_id == mid
                        else link.from_memory_id
                    )
                    if other_id in seen_mem:
                        continue
                    other = self.get(other_id)
                    if other is None or other.project != root.project:
                        continue
                    if other.status == "archived":
                        continue
                    seen_mem.add(other_id)
                    next_frontier.add(other_id)
                    results.append((other, link))
                    if len(results) >= limit:
                        break
                if len(results) >= limit:
                    break
            frontier = next_frontier
        return results

    def update_memory_link_confidence(
        self,
        link_id: int,
        confidence: float,
        *,
        user: User | None = None,
    ) -> MemoryLink:
        conf = float(confidence)
        if conf < 0 or conf > 1:
            raise ValidationError("confidence must be between 0 and 1")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory_links WHERE id = %s", (int(link_id),)
            ).fetchone()
            if row is None:
                raise KeyError(f"Link {link_id} not found")
            if user is not None:
                self.require_project_access(user, row["project"])
            now = utc_now()
            conn.execute(
                "UPDATE memory_links SET confidence = %s, updated_at = %s WHERE id = %s",
                (conf, now, int(link_id)),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM memory_links WHERE id = %s", (int(link_id),)
            ).fetchone()
        return self._row_to_link(row)
