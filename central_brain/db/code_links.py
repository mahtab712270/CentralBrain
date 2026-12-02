"""Phase 12.4: links between memories and code entities, stale-link review, suggestions, code citations.

Rules: a memory may only link to code in its own space; links never change the memory; an ingest that modifies or
removes a linked entity's file marks the link stale (12.1) and it shows under "needs review" until someone re-links
(re-verifies) or unlinks it. Suggestions are read-only proposals; nothing is linked automatically.
"""

from __future__ import annotations

import re
from typing import Any

from central_brain.db.code_graph_read import _ENTITY_COLS, _row, parse_ref
from central_brain.models import ForbiddenError, User, ValidationError

RELATIONS = ("mentions", "implements", "verified_by")
SUGGEST_KINDS = ("controller", "db_context", "class", "interface", "db_table", "db_procedure", "config_key",
                 "api_endpoint", "enum", "record", "struct")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[.:/][A-Za-z_][A-Za-z0-9_]*)*")
_STOP = frozenset({"the", "and", "for", "with", "this", "that", "from", "into", "when", "what", "which", "where", "uses",
                   "used", "using", "code", "class", "table", "index", "data", "home", "list", "save", "edit", "view",
                   "create", "delete", "update", "get", "post", "true", "false", "null", "string", "int", "void"})


def code_terms(text: str, *, max_terms: int = 40) -> list[str]:
    """Identifier-like terms worth looking up in the code graph (CamelCase, snake_case, a.b, routes, keys)."""
    out: list[str] = []
    for t in _IDENT.findall(text or ""):
        t = t.strip(".:/")
        low = t.lower()
        if len(t) < 4 or low in _STOP:
            continue
        looks_code = (any(c.isupper() for c in t[1:]) or "_" in t or "." in t or ":" in t or "/" in t
                      or t[:1].isupper() and len(t) >= 6)
        if looks_code and low not in (x.lower() for x in out):
            out.append(t)
        if len(out) >= max_terms:
            break
    return out


class CodeLinksMixin:
    def _memory_space(self, conn: Any, memory_id: int) -> dict[str, Any]:
        r = conn.execute("SELECT id, project, content, status FROM memories WHERE id = %s", (int(memory_id),)).fetchone()
        if r is None:
            raise KeyError("Memory not found")
        return dict(r)

    def _memory_for(self, conn: Any, memory_id: int, user: User, scope: str) -> dict[str, Any]:
        m = self._memory_space(conn, memory_id)
        try:
            self.require_project_access(user, m["project"], scope)  # type: ignore[attr-defined]
        except ForbiddenError:
            if scope == "read":
                raise KeyError("Memory not found") from None
            if self.can_access_project(user, m["project"], "read"):  # type: ignore[attr-defined]
                raise
            raise KeyError("Memory not found") from None
        return m

    def memory_code_link(self, memory_id: int, entity: Any, *, actor: User, relation: str = "mentions") -> dict[str, Any]:
        relation = (relation or "mentions").strip().lower()
        if relation not in RELATIONS:
            raise ValidationError("relation must be mentions, implements or verified_by")
        eid = parse_ref(entity)
        with self.connect() as conn:  # type: ignore[attr-defined]
            m = self._memory_for(conn, memory_id, actor, "write")
            e = conn.execute(f"SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id "
                             "WHERE e.id = %s AND e.removed_at IS NULL AND e.project = %s", (eid, m["project"])).fetchone()
            if e is None:
                raise KeyError("Code entity not found in this memory's space")
            r = conn.execute(
                "INSERT INTO memory_code_refs (memory_id, entity_id, relation, created_by) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (memory_id, entity_id, relation) DO UPDATE SET stale = FALSE, stale_reason = '' "
                "RETURNING id, (xmax = 0) AS created", (m["id"], eid, relation, actor.id)).fetchone()
        self.write_audit(action="code_graph.link", user=actor, project=m["project"],  # type: ignore[attr-defined]
                         target_type="memory", target_id=str(m["id"]),
                         detail={"entity_id": eid, "relation": relation, "created": bool(r["created"])})
        return {"memory_id": m["id"], "entity": _row(dict(e), brief=True), "relation": relation,
                "status": "linked" if r["created"] else "re-verified"}

    def memory_code_unlink(self, memory_id: int, entity: Any, *, actor: User, relation: str = "") -> dict[str, Any]:
        eid = parse_ref(entity)
        with self.connect() as conn:  # type: ignore[attr-defined]
            m = self._memory_for(conn, memory_id, actor, "write")
            n = conn.execute("DELETE FROM memory_code_refs WHERE memory_id = %s AND entity_id = %s "
                             "AND (%s = '' OR relation = %s)", (m["id"], eid, relation, relation)).rowcount
        if n:
            self.write_audit(action="code_graph.unlink", user=actor, project=m["project"],  # type: ignore[attr-defined]
                             target_type="memory", target_id=str(m["id"]), detail={"entity_id": eid, "removed": n})
        return {"memory_id": m["id"], "removed": n}

    def memory_code_links(self, memory_id: int, *, user: User) -> dict[str, Any]:
        with self.connect() as conn:  # type: ignore[attr-defined]
            m = self._memory_for(conn, memory_id, user, "read")
            rows = conn.execute(
                f"SELECT r.relation, r.stale, r.stale_reason, r.created_at, e.removed_at, {_ENTITY_COLS} "
                "FROM memory_code_refs r JOIN code_entities e ON e.id = r.entity_id JOIN code_sources s ON s.id = e.source_id "
                "WHERE r.memory_id = %s ORDER BY r.stale DESC, e.kind, e.name", (m["id"],)).fetchall()
        return {"memory_id": m["id"], "space": m["project"], "links": [
            {**_row(dict(r), brief=True), "relation": r["relation"], "stale": r["stale"],
             "stale_reason": r["stale_reason"] or None, "removed": r["removed_at"] is not None} for r in rows]}

    def code_link_suggest(self, memory_id: int, *, user: User, limit: int = 10) -> dict[str, Any]:
        """Entities in the memory's space whose exact name appears in the memory text (proposals only)."""
        with self.connect() as conn:  # type: ignore[attr-defined]
            m = self._memory_for(conn, memory_id, user, "read")
            terms = code_terms(m["content"])
            if not terms:
                return {"memory_id": m["id"], "suggestions": []}
            lows = [t.lower() for t in terms]
            rows = conn.execute(
                f"""SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id
                    WHERE e.project = %s AND e.removed_at IS NULL AND e.kind = ANY(%s)
                      AND (lower(e.name) = ANY(%s) OR lower(e.attrs->>'route') = ANY(%s))
                      AND NOT EXISTS (SELECT 1 FROM memory_code_refs r WHERE r.memory_id = %s AND r.entity_id = e.id)
                    ORDER BY CASE e.kind WHEN 'controller' THEN 0 WHEN 'db_context' THEN 0 WHEN 'db_table' THEN 1
                             WHEN 'class' THEN 2 ELSE 3 END, e.name, e.id LIMIT %s""",
                (m["project"], list(SUGGEST_KINDS), lows, lows, m["id"], max(1, min(50, int(limit or 10))))).fetchall()
        return {"memory_id": m["id"], "suggestions": [{**_row(dict(r), brief=True), "relation": "mentions"} for r in rows]}

    def code_stale_links(self, space: str, *, user: User, limit: int = 100) -> dict[str, Any]:
        """Memories whose linked code changed or disappeared ("needs review")."""
        self.require_project_access(user, space, "read")  # type: ignore[attr-defined]
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"SELECT r.memory_id, left(m.content, 160) AS lead, r.relation, r.stale_reason, e.removed_at, {_ENTITY_COLS} "
                "FROM memory_code_refs r JOIN code_entities e ON e.id = r.entity_id JOIN code_sources s ON s.id = e.source_id "
                "JOIN memories m ON m.id = r.memory_id WHERE r.stale AND e.project = %s AND m.project = %s "
                "ORDER BY r.memory_id DESC LIMIT %s", (space, space, max(1, min(500, int(limit or 100))))).fetchall()
        return {"space": space, "total": len(rows), "items": [
            {"memory_id": r["memory_id"], "lead": r["lead"], "relation": r["relation"], "reason": r["stale_reason"],
             "entity": {**_row(dict(r), brief=True), "removed": r["removed_at"] is not None}} for r in rows]}

    def code_refs_for_question(self, question: str, *, user: User, limit: int = 5) -> list[dict[str, Any]]:
        """Code entities named in a question (exact names), in spaces the user may read, cited as C-<id>."""
        terms = code_terms(question)
        if not terms:
            return []
        spaces = self._code_spaces(user, None)  # type: ignore[attr-defined]
        if not spaces:
            return []
        lows = [t.lower() for t in terms]
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id
                    WHERE e.project = ANY(%s) AND e.removed_at IS NULL AND e.kind = ANY(%s)
                      AND (lower(e.name) = ANY(%s) OR lower(e.attrs->>'route') = ANY(%s))
                    ORDER BY CASE e.kind WHEN 'controller' THEN 0 WHEN 'db_context' THEN 0 WHEN 'db_table' THEN 1
                             WHEN 'class' THEN 2 ELSE 3 END, e.id LIMIT %s""",
                (spaces, list(SUGGEST_KINDS), lows, lows, max(1, min(10, limit)))).fetchall()
        return [_row(dict(r), brief=True) for r in rows]

    def code_entity_memories(self, entity: Any, *, user: User) -> list[dict[str, Any]]:
        """Memories linked to an entity (same space only; the entity must be readable)."""
        with self.connect() as conn:  # type: ignore[attr-defined]
            e = self._code_entity(conn, user, entity)  # type: ignore[attr-defined]
            rows = conn.execute(
                "SELECT r.memory_id, r.relation, r.stale, r.stale_reason, left(m.content, 160) AS lead, m.status "
                "FROM memory_code_refs r JOIN memories m ON m.id = r.memory_id "
                "WHERE r.entity_id = %s AND m.project = %s ORDER BY r.stale DESC, r.memory_id DESC LIMIT 100",
                (e["id"], e["project"])).fetchall()
        return [dict(r) for r in rows]
