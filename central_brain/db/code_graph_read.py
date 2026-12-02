"""Phase 12.3: read side of the code graph (search, entity, neighbours, impact, changes, communities, endpoints).

Every call filters by the spaces the caller may read. An entity in a space the caller cannot read is reported as
"not found" (never "forbidden"), so ids cannot be probed across spaces.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from typing import Any

from central_brain.models import ForbiddenError, User, ValidationError

MAX_LIMIT = 100
IMPACT_KINDS = ("calls", "references", "uses", "injects", "inherits", "implements", "maps_to", "depends_on", "binds",
                "reads", "writes", "references_config", "renders")
NEIGHBOUR_KINDS_DEFAULT = None  # all
_REF = re.compile(r"^\s*C-?(\d{1,18})\s*$", re.I)
_ENTITY_COLS = ("e.id, e.project, s.name AS source, e.kind, e.name, e.qualified_name, e.path, e.line, e.signature, "
                "e.attrs")
_ATTR_KEEP = ("namespace", "route", "verbs", "authorize", "filters", "action", "api", "area", "qualified", "via",
              "version", "route_source")


def _lim(n: Any, default: int = 20, cap: int = MAX_LIMIT) -> int:
    try:
        v = int(n)
    except (TypeError, ValueError):
        v = default
    return max(1, min(cap, v))


def parse_ref(ref: Any) -> int:
    if isinstance(ref, int) and ref > 0:
        return ref
    m = _REF.match(str(ref or ""))
    if not m:
        raise ValidationError("entity must be an id like C-123")
    return int(m.group(1))


def _row(r: dict[str, Any], *, brief: bool = False) -> dict[str, Any]:
    attrs = r.get("attrs") or {}
    out: dict[str, Any] = {"ref": f"C-{r['id']}", "id": r["id"], "space": r["project"], "source": r.get("source"),
                           "kind": r["kind"], "name": r["name"], "path": r["path"] or None, "line": r["line"]}
    if not brief:
        if r.get("signature"):
            out["signature"] = r["signature"]
        keep = {k: attrs[k] for k in _ATTR_KEEP if k in attrs}
        if keep:
            out["attrs"] = keep
    elif r["kind"] == "api_endpoint" and attrs.get("route"):
        out["route"] = attrs["route"]
    return out

def _hop_label(kind: str, direction: str) -> str:
    k = kind or "related"
    return f"--{k}-->" if direction == "out" else f"<--{k}--"


def _path_row(r: dict[str, Any]) -> dict[str, Any]:
    out = _row(dict(r))
    qn = r.get("qualified_name")
    if qn:
        out["qualified_name"] = qn
    if "rank" in r and r["rank"] is not None:
        out["rank"] = r["rank"]
    return out


def _path_citations(nodes: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for n in nodes:
        path = n.get("path") or ""
        line = n.get("line")
        if not path:
            continue
        cite = f"{path}:{line}" if line else path
        if cite not in seen:
            seen.add(cite)
            out.append(cite)
    return out


def _path_text(nodes: list[dict[str, Any]], labels: list[str]) -> str:
    if not nodes:
        return ""
    parts = [str(nodes[0].get("name") or nodes[0]["ref"])]
    for i, label in enumerate(labels):
        nxt = nodes[i + 1] if i + 1 < len(nodes) else {}
        parts.append(f" {label} {nxt.get('name') or nxt.get('ref') or '?'}")
    return "".join(parts)


def _path_result(
    *,
    hops: int,
    max_hops: int,
    ms: float,
    nodes: list[dict[str, Any]],
    walk_edges: list[tuple[int, str, str, Any, int, int]],
    start_res: dict[str, Any],
    end_res: dict[str, Any],
) -> dict[str, Any]:
    """``walk_edges``: (to_id, kind, direction, confidence, edge_src, edge_dst)."""
    labels = [_hop_label(kind, direction) for _, kind, direction, _, _, _ in walk_edges]
    edges: list[dict[str, Any]] = []
    for i, (_to_id, kind, direction, conf, edge_src, edge_dst) in enumerate(walk_edges):
        edges.append({
            "from": nodes[i]["ref"],
            "to": nodes[i + 1]["ref"],
            "src": f"C-{edge_src}",
            "dst": f"C-{edge_dst}",
            "kind": kind,
            "direction": "forward" if direction == "out" else "backward",
            "label": _hop_label(kind, direction),
            "confidence": conf,
        })
    return {
        "found": True,
        "hops": hops,
        "max_hops": max_hops,
        "ms": ms,
        "text": _path_text(nodes, labels),
        "nodes": nodes,
        "edges": edges,
        "citations": _path_citations(nodes),
        "from": start_res,
        "to": end_res,
        "graph": _path_graph_payload(nodes, edges),
    }


def _path_graph_payload(
    nodes: list[dict[str, Any]], edges: list[dict[str, Any]],
) -> dict[str, Any]:
    vis_nodes = []
    for n in nodes:
        cite = f"{n['path']}:{n['line']}" if n.get("path") and n.get("line") else (n.get("path") or "")
        title = f"{n.get('kind') or 'entity'} {n.get('qualified_name') or n.get('name') or n['ref']}"
        if cite:
            title += f" ({cite})"
        vis_nodes.append({
            "id": n["ref"],
            "label": n.get("name") or n["ref"],
            "kind": n.get("kind") or "entity",
            "title": title,
            "url": f"/code/entity/{n['ref']}",
            "path": True,
        })
    vis_edges = []
    seen: set[tuple[str, str, str]] = set()
    for e in edges:
        a, b, kind = e["src"], e["dst"], e.get("kind") or ""
        key = (a, b, kind)
        if key in seen:
            continue
        seen.add(key)
        vis_edges.append({
            "from": a,
            "to": b,
            "kind": kind,
            "label": kind,
            "path": True,
            "arrows": "to",
        })
    return {"nodes": vis_nodes, "edges": vis_edges}


def _shortest_path_undirected(
    conn: Any, project: str, src_id: int, dst_id: int, max_hops: int,
) -> list[tuple[int, str, str, Any, int, int]] | None:
    """Bounded BFS over undirected ``code_edges``.

    Each hop is ``(node_id, kind, direction, confidence, edge_src, edge_dst)``
    where ``direction`` is ``out`` if the walk followed src→dst.
    """
    if max_hops <= 0:
        return None
    adj = _load_adjacency(conn, project)
    parent: dict[int, tuple[int, str, str, Any, int, int] | None] = {src_id: None}
    dist = {src_id: 0}
    q: deque[int] = deque([src_id])
    found = False
    while q:
        node = q.popleft()
        d = dist[node]
        if d >= max_hops:
            continue
        neighbors = sorted(adj.get(node, []), key=lambda x: (x[0], x[1], x[2]))
        for other, kind, direction, conf, e_src, e_dst in neighbors:
            if other in parent:
                continue
            parent[other] = (node, kind, direction, conf, e_src, e_dst)
            dist[other] = d + 1
            if other == dst_id:
                found = True
                q.clear()
                break
            q.append(other)
    if not found:
        return None
    walk: list[tuple[int, str, str, Any, int, int]] = []
    cur = dst_id
    while cur != src_id:
        step = parent[cur]
        if step is None:
            return None
        prev, kind, direction, conf, e_src, e_dst = step
        walk.append((cur, kind, direction, conf, e_src, e_dst))
        cur = prev
    walk.reverse()
    return walk


def _load_adjacency(
    conn: Any, project: str,
) -> dict[int, list[tuple[int, str, str, Any, int, int]]]:
    rows = conn.execute(
        """
        SELECT e.src_id, e.dst_id, e.kind, e.confidence_label
        FROM code_edges e
        WHERE e.project = %s AND e.removed_at IS NULL
        """,
        (project,),
    ).fetchall()
    adj: dict[int, list[tuple[int, str, str, Any, int, int]]] = defaultdict(list)
    for r in rows:
        rec = dict(r)
        src, dst, kind, conf = rec["src_id"], rec["dst_id"], rec["kind"], rec["confidence_label"]
        adj[src].append((dst, kind, "out", conf, src, dst))
        adj[dst].append((src, kind, "in", conf, src, dst))
    return adj

class CodeGraphReadMixin:
    # --- scope -----------------------------------------------------------
    def _code_spaces(self, user: User, space: str | None) -> list[str]:
        if space:
            self.require_project_access(user, space, "read")  # type: ignore[attr-defined]
            return [space]
        allowed = self.allowed_projects(user)  # type: ignore[attr-defined]
        with self.connect() as conn:  # type: ignore[attr-defined]
            have = [r["project"] for r in conn.execute("SELECT DISTINCT project FROM code_sources ORDER BY 1")]
        return have if allowed is None else [p for p in have if p in set(allowed)]

    def _code_entity(self, conn: Any, user: User, ref: Any) -> dict[str, Any]:
        eid = parse_ref(ref)
        r = conn.execute(f"SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id "
                         "WHERE e.id = %s AND e.removed_at IS NULL", (eid,)).fetchone()
        if r is None:
            raise KeyError("Code entity not found")
        try:
            self.require_project_access(user, r["project"], "read")  # type: ignore[attr-defined]
        except ForbiddenError:
            raise KeyError("Code entity not found") from None
        return dict(r)

    # --- search ------------------------------------------------------------
    def code_search(self, query: str, *, user: User, space: str | None = None, kinds: list[str] | None = None,
                    limit: int = 20) -> dict[str, Any]:
        q = " ".join((query or "").split())
        if not q:
            raise ValidationError("Give a search term")
        if len(q) > 200:
            raise ValidationError("Search term too long (max 200)")
        spaces = self._code_spaces(user, space)
        lim = _lim(limit)
        if not spaces:
            return {"query": q, "results": [], "spaces": []}
        like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        params: list[Any] = [q.lower(), q.lower() + "%", q.lower() + ".%", spaces, like, like, like, like]
        kind_sql = ""
        if kinds:
            kind_sql = " AND e.kind = ANY(%s)"
            params.append([str(k) for k in kinds][:20])
        params.append(lim)
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"""
                SELECT {_ENTITY_COLS},
                  CASE WHEN lower(e.name) = %s THEN 0
                       WHEN lower(e.name) LIKE %s OR lower(e.name) LIKE %s THEN 1
                       ELSE 2 END AS rank,
                  (SELECT COUNT(*) FROM code_edges d WHERE d.dst_id = e.id AND d.removed_at IS NULL) AS indeg
                FROM code_entities e JOIN code_sources s ON s.id = e.source_id
                WHERE e.project = ANY(%s) AND e.removed_at IS NULL AND e.kind <> 'external'
                  AND (e.name ILIKE %s OR e.qualified_name ILIKE %s OR e.path ILIKE %s
                       OR (e.kind = 'api_endpoint' AND e.attrs->>'route' ILIKE %s)){kind_sql}
                ORDER BY rank,
                  CASE e.kind WHEN 'controller' THEN 0 WHEN 'db_context' THEN 0 WHEN 'class' THEN 1 WHEN 'interface' THEN 1
                    WHEN 'api_endpoint' THEN 2 WHEN 'db_table' THEN 2 WHEN 'method' THEN 3 WHEN 'file' THEN 4 ELSE 5 END,
                  indeg DESC, length(e.name), e.id
                LIMIT %s
                """, params).fetchall()
        return {"query": q, "spaces": spaces, "results": [_row(dict(r)) for r in rows]}

    # --- entity + neighbours -------------------------------------------------
    def _edges(self, conn: Any, ids: list[int], direction: str, kinds: list[str] | None, limit: int) -> list[dict]:
        col, other = ("src_id", "dst_id") if direction == "out" else ("dst_id", "src_id")
        params: list[Any] = [ids]
        kind_sql = ""
        if kinds:
            kind_sql = " AND g.kind = ANY(%s)"
            params.append(kinds)
        params.append(limit)
        return [dict(r) for r in conn.execute(
            f"""
            SELECT g.{col} AS from_id, g.kind AS edge, g.confidence_label AS confidence, {_ENTITY_COLS}
            FROM code_edges g JOIN code_entities e ON e.id = g.{other} JOIN code_sources s ON s.id = e.source_id
            WHERE g.{col} = ANY(%s) AND g.removed_at IS NULL AND e.removed_at IS NULL{kind_sql}
            ORDER BY g.kind, e.kind, e.name LIMIT %s
            """, params).fetchall()]

    def code_entity_get(self, ref: Any, *, user: User, limit: int = 30) -> dict[str, Any]:
        lim = _lim(limit, 30)
        with self.connect() as conn:  # type: ignore[attr-defined]
            e = self._code_entity(conn, user, ref)
            out_e = self._edges(conn, [e["id"]], "out", None, 500)
            in_e = self._edges(conn, [e["id"]], "in", None, 500)
            refs = conn.execute("SELECT COUNT(*) n, COUNT(*) FILTER (WHERE stale) s FROM memory_code_refs WHERE entity_id = %s",
                                (e["id"],)).fetchone()

        def group(rows: list[dict]) -> dict[str, Any]:
            g: dict[str, Any] = {}
            for r in rows:
                b = g.setdefault(r["edge"], {"count": 0, "items": []})
                b["count"] += 1
                if len(b["items"]) < lim:
                    b["items"].append({**_row(r, brief=True), "confidence": r["confidence"]})
            return g

        return {"entity": _row(e), "out": group(out_e), "in": group(in_e),
                "memory_links": {"total": refs["n"], "stale": refs["s"]}}

    def code_graph_query(self, ref: Any, *, user: User, direction: str = "both", edge_kinds: list[str] | None = None,
                         depth: int = 1, limit: int = 100) -> dict[str, Any]:
        if direction not in ("out", "in", "both"):
            raise ValidationError("direction must be out, in or both")
        d = max(1, min(2, int(depth or 1)))
        lim = _lim(limit, 100, 300)
        kinds = [str(k) for k in edge_kinds][:20] if edge_kinds else None
        with self.connect() as conn:  # type: ignore[attr-defined]
            root = self._code_entity(conn, user, ref)
            seen = {root["id"]: 0}
            nodes: dict[int, dict[str, Any]] = {}
            edges: list[dict[str, Any]] = []
            frontier = [root["id"]]
            for level in range(1, d + 1):
                nxt: list[int] = []
                for dirn in (("out", "in") if direction == "both" else (direction,)):
                    for r in self._edges(conn, frontier, dirn, kinds, lim * 3):
                        if r["project"] != root["project"]:
                            continue
                        if r["id"] not in seen:
                            if len(nodes) >= lim:
                                continue
                            seen[r["id"]] = level
                            nodes[r["id"]] = {**_row(r, brief=True), "depth": level}
                            nxt.append(r["id"])
                        a, b = (r["from_id"], r["id"]) if dirn == "out" else (r["id"], r["from_id"])
                        edges.append({"src": f"C-{a}", "dst": f"C-{b}", "kind": r["edge"], "confidence": r["confidence"]})
                frontier = nxt
                if not frontier or len(nodes) >= lim:
                    break
        uniq = {(x["src"], x["dst"], x["kind"]): x for x in edges}
        return {"root": _row(root), "depth": d, "nodes": list(nodes.values()), "edges": list(uniq.values())[: lim * 3],
                "truncated": len(nodes) >= lim}

    def code_impact(self, ref: Any, *, user: User, depth: int = 3, limit: int = 200) -> dict[str, Any]:
        """What depends on this entity: reverse edges (calls, uses, references, maps_to, ...) up to ``depth``,
        then the endpoints exposed by any controller reached."""
        d = max(1, min(4, int(depth or 3)))
        lim = _lim(limit, 200, 1000)
        with self.connect() as conn:  # type: ignore[attr-defined]
            root = self._code_entity(conn, user, ref)
            seen: dict[int, dict[str, Any]] = {}
            frontier = [root["id"]]
            for level in range(1, d + 1):
                nxt = []
                for r in self._edges(conn, frontier, "in", list(IMPACT_KINDS), lim * 4):
                    if r["id"] == root["id"] or r["id"] in seen or r["project"] != root["project"]:
                        continue
                    seen[r["id"]] = {**_row(r, brief=True), "depth": level, "via": r["edge"]}
                    nxt.append(r["id"])
                frontier = nxt
                if not frontier or len(seen) >= lim:
                    break
            ctrl = [i for i, v in seen.items() if v["kind"] == "controller"]
            if root["kind"] == "controller":
                ctrl.append(root["id"])
            if ctrl:
                for r in self._edges(conn, ctrl, "out", ["exposes"], lim * 4):
                    if r["id"] not in seen:
                        seen[r["id"]] = {**_row(r, brief=True), "depth": d + 1, "via": "exposes"}
        by_kind: dict[str, list[dict[str, Any]]] = {}
        for v in sorted(seen.values(), key=lambda x: (x["depth"], x["kind"], x["name"])):
            by_kind.setdefault(v["kind"], []).append(v)
        return {"entity": _row(root), "depth": d, "total": len(seen),
                "summary": {k: len(v) for k, v in by_kind.items()},
                "affected": {k: v[:lim] for k, v in by_kind.items()}, "truncated": len(seen) >= lim}

    # --- per-space views -----------------------------------------------------
    def _source_ids(self, conn: Any, space: str, source: str | None) -> list[int]:
        rows = conn.execute("SELECT id FROM code_sources WHERE project = %s AND (%s::text IS NULL OR name = %s)",
                            (space, source, source)).fetchall()
        return [r["id"] for r in rows]

    def code_changes(self, space: str, *, user: User, source: str | None = None, runs: int = 5,
                     limit: int = 100) -> dict[str, Any]:
        self.require_project_access(user, space, "read")  # type: ignore[attr-defined]
        lim = _lim(limit, 100, 500)
        with self.connect() as conn:  # type: ignore[attr-defined]
            sids = self._source_ids(conn, space, source)
            rs = conn.execute(
                "SELECT r.id, s.name AS source, r.mode, r.status, r.snapshot_id, r.counts, r.started_at, r.finished_at "
                "FROM code_index_runs r JOIN code_sources s ON s.id = r.source_id WHERE r.source_id = ANY(%s) "
                "ORDER BY r.id DESC LIMIT %s", (sids, max(1, min(20, int(runs or 5))))).fetchall()
            out = []
            for r in rs:
                ch = conn.execute("SELECT path, change FROM code_file_changes WHERE run_id = %s ORDER BY change, path LIMIT %s",
                                  (r["id"], lim)).fetchall()
                tot = conn.execute("SELECT change, COUNT(*) n FROM code_file_changes WHERE run_id = %s GROUP BY change",
                                   (r["id"],)).fetchall()
                out.append({"run_id": r["id"], "source": r["source"], "mode": r["mode"], "status": r["status"],
                            "snapshot_id": r["snapshot_id"], "counts": r["counts"],
                            "started_at": r["started_at"].isoformat() if r["started_at"] else None,
                            "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None,
                            "changes": {t["change"]: t["n"] for t in tot}, "files": [dict(c) for c in ch]})
        return {"space": space, "runs": out}

    def code_communities(self, space: str, *, user: User, source: str | None = None, limit: int = 30) -> dict[str, Any]:
        self.require_project_access(user, space, "read")  # type: ignore[attr-defined]
        lim = _lim(limit, 30)
        with self.connect() as conn:  # type: ignore[attr-defined]
            sids = self._source_ids(conn, space, source)
            rows = conn.execute("SELECT c.id, s.name AS source, c.community_key, c.label, c.size, c.god_node_ids "
                                "FROM code_communities c JOIN code_sources s ON s.id = c.source_id "
                                "WHERE c.source_id = ANY(%s) ORDER BY c.size DESC, c.id LIMIT %s", (sids, lim)).fetchall()
            ids = sorted({g for r in rows for g in (r["god_node_ids"] or [])})
            names = {r["id"]: _row(dict(r), brief=True) for r in conn.execute(
                f"SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id "
                "WHERE e.id = ANY(%s) AND e.removed_at IS NULL", (ids,))}
        return {"space": space, "communities": [
            {"label": r["label"], "source": r["source"], "size": r["size"],
             "god_nodes": [names[g] for g in (r["god_node_ids"] or []) if g in names]} for r in rows]}

    def code_god_nodes(self, space: str, *, user: User, source: str | None = None, kinds: list[str] | None = None,
                       limit: int = 20) -> dict[str, Any]:
        """Most connected entities (in + out edges), excluding externals and files."""
        self.require_project_access(user, space, "read")  # type: ignore[attr-defined]
        lim = _lim(limit)
        ks = [str(k) for k in kinds][:20] if kinds else ["class", "interface", "controller", "db_context", "db_table",
                                                         "method", "struct", "record", "enum"]
        with self.connect() as conn:  # type: ignore[attr-defined]
            sids = self._source_ids(conn, space, source)
            rows = conn.execute(
                f"""
                WITH deg AS (
                  SELECT id, SUM(n) AS degree FROM (
                    SELECT src_id AS id, COUNT(*) n FROM code_edges WHERE source_id = ANY(%s) AND removed_at IS NULL GROUP BY 1
                    UNION ALL
                    SELECT dst_id, COUNT(*) FROM code_edges WHERE source_id = ANY(%s) AND removed_at IS NULL GROUP BY 1) x
                  GROUP BY id)
                SELECT {_ENTITY_COLS}, deg.degree FROM deg JOIN code_entities e ON e.id = deg.id
                JOIN code_sources s ON s.id = e.source_id
                WHERE e.removed_at IS NULL AND e.kind = ANY(%s) ORDER BY deg.degree DESC, e.id LIMIT %s
                """, (sids, sids, ks, lim)).fetchall()
        return {"space": space, "nodes": [{**_row(dict(r), brief=True), "degree": int(r["degree"])} for r in rows]}

    def code_endpoints(self, space: str, *, user: User, query: str = "", authorize: bool | None = None,
                       filter_name: str = "", verb: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        self.require_project_access(user, space, "read")  # type: ignore[attr-defined]
        lim = _lim(limit, 50, 500)
        where = ["e.project = %s", "e.kind = 'api_endpoint'", "e.removed_at IS NULL"]
        params: list[Any] = [space]
        if query:
            where.append("(e.attrs->>'route' ILIKE %s OR e.path ILIKE %s)")
            like = "%" + query.strip()[:200].replace("%", "\\%").replace("_", "\\_") + "%"
            params += [like, like]
        if authorize is not None:
            where.append("COALESCE((e.attrs->>'authorize')::boolean, false) = %s")
            params.append(bool(authorize))
        if filter_name:
            where.append("e.attrs->'filters' ? %s")
            params.append(filter_name.strip()[:120])
        if verb:
            where.append("e.attrs->'verbs' ? %s")
            params.append(verb.strip().upper()[:10])
        sql_where = " AND ".join(where)
        with self.connect() as conn:  # type: ignore[attr-defined]
            total = conn.execute(f"SELECT COUNT(*) n FROM code_entities e WHERE {sql_where}", params).fetchone()["n"]
            rows = conn.execute(
                f"SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id WHERE {sql_where} "
                "ORDER BY e.attrs->>'route', e.id LIMIT %s OFFSET %s", [*params, lim, max(0, int(offset or 0))]).fetchall()
        return {"space": space, "total": total, "endpoints": [_row(dict(r)) for r in rows]}

    def resolve_code_name(
        self, query: str, *, user: User, space: str, limit: int = 8,
    ) -> dict[str, Any]:
        """Resolve a C-id, qualified name or fuzzy name in one space.

        Returns ``{"entity": row, "query": ...}`` when unique, or
        ``{"candidates": [...], "query": ...}`` when ambiguous or missing.
        Cross-space hits are omitted (not found).
        """
        q = (query or "").strip()
        if not q:
            raise ValidationError("start and end are required")
        lim = _lim(limit, 8, 20)
        with self.connect() as conn:  # type: ignore[attr-defined]
            spaces = self._code_spaces(user, space)
            return self._resolve_code_name(conn, user, spaces, q, limit=lim)

    def _resolve_code_name(
        self,
        conn: Any,
        user: User,
        spaces: list[str],
        query: str,
        *,
        limit: int = 8,
    ) -> dict[str, Any]:
        empty: dict[str, Any] = {"candidates": [], "query": query}
        if not spaces:
            return empty
        if _REF.match(query):
            try:
                row = self._code_entity(conn, user, query)
            except (KeyError, ValidationError):
                return empty
            if row["project"] not in spaces:
                return empty
            return {"entity": _path_row(row), "query": query}

        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        prefix = query.lower() + "%"
        rows = conn.execute(
            f"""
            SELECT {_ENTITY_COLS},
              CASE
                WHEN lower(e.name) = lower(%s) THEN 0
                WHEN lower(e.qualified_name) = lower(%s) THEN 1
                WHEN lower(e.name) LIKE %s THEN 2
                WHEN lower(e.qualified_name) LIKE %s THEN 3
                WHEN e.name ILIKE %s THEN 4
                ELSE 5
              END AS rank
            FROM code_entities e JOIN code_sources s ON s.id = e.source_id
            WHERE e.project = ANY(%s) AND e.removed_at IS NULL
              AND (e.name ILIKE %s OR e.qualified_name ILIKE %s OR e.path ILIKE %s
                   OR (e.kind = 'api_endpoint' AND e.attrs->>'route' ILIKE %s))
            ORDER BY rank, e.name, e.id
            LIMIT %s
            """,
            (query, query, prefix, prefix, like, spaces, like, like, like, like, limit),
        ).fetchall()
        hits = [_path_row(dict(r)) for r in rows]
        if not hits:
            return empty
        best = hits[0]["rank"]
        tied = [h for h in hits if h["rank"] == best]
        if len(tied) == 1 and (best <= 1 or (best <= 3 and len(hits) == 1)):
            return {"entity": tied[0], "query": query}
        if len(hits) == 1:
            return {"entity": hits[0], "query": query}
        return {"candidates": hits, "query": query}

    def code_path(
        self,
        start: str,
        end: str,
        *,
        user: User,
        space: str,
        max_hops: int = 6,
    ) -> dict[str, Any]:
        """Undirected shortest path over ``code_edges`` in one space.

        Hop labels follow Graphify: ``--kind-->`` along an edge, ``<--kind--``
        against it. ``start`` / ``end`` may be a C-id, qualified name, or fuzzy
        name. ``max_hops`` defaults to 6 (cap 12).
        """
        t0 = time.perf_counter()
        space = (space or "").strip()
        if not space:
            raise ValidationError("space is required")
        start_q = (start or "").strip()
        end_q = (end or "").strip()
        if not start_q or not end_q:
            raise ValidationError("start and end are required")
        try:
            hops_cap = int(max_hops)
        except (TypeError, ValueError) as exc:
            raise ValidationError("max_hops must be an integer") from exc
        if hops_cap < 0 or hops_cap > 12:
            raise ValidationError("max_hops must be between 0 and 12")

        def elapsed() -> float:
            return round((time.perf_counter() - t0) * 1000, 1)

        with self.connect() as conn:  # type: ignore[attr-defined]
            spaces = self._code_spaces(user, space)
            src_res = self._resolve_code_name(conn, user, spaces, start_q)
            dst_res = self._resolve_code_name(conn, user, spaces, end_q)
            src_ent = src_res.get("entity")
            dst_ent = dst_res.get("entity")
            if src_ent is None or dst_ent is None:
                return {
                    "found": False,
                    "ambiguous": bool(src_res.get("candidates") or dst_res.get("candidates")),
                    "max_hops": hops_cap,
                    "ms": elapsed(),
                    "from": src_res,
                    "to": dst_res,
                    "nodes": [],
                    "edges": [],
                    "citations": [],
                    "text": "",
                    "graph": {"nodes": [], "edges": []},
                }
            src_id = int(src_ent["id"])
            dst_id = int(dst_ent["id"])
            if src_id == dst_id:
                return _path_result(
                    hops=0,
                    max_hops=hops_cap,
                    ms=elapsed(),
                    nodes=[src_ent],
                    walk_edges=[],
                    start_res=src_res,
                    end_res=dst_res,
                )
            walk = _shortest_path_undirected(conn, space, src_id, dst_id, hops_cap)
            if walk is None:
                return {
                    "found": False,
                    "ambiguous": False,
                    "reason": f"no path within {hops_cap} hops",
                    "max_hops": hops_cap,
                    "ms": elapsed(),
                    "from": src_res,
                    "to": dst_res,
                    "nodes": [src_ent, dst_ent],
                    "edges": [],
                    "citations": _path_citations([src_ent, dst_ent]),
                    "text": "",
                    "graph": {"nodes": [], "edges": []},
                }
            id_order = [src_id] + [step[0] for step in walk]
            rows = conn.execute(
                f"SELECT {_ENTITY_COLS} FROM code_entities e JOIN code_sources s ON s.id = e.source_id "
                "WHERE e.id = ANY(%s) AND e.removed_at IS NULL",
                (id_order,),
            ).fetchall()
            by_id = {r["id"]: r for r in rows}
            nodes = [_path_row(dict(by_id[i])) for i in id_order if i in by_id]
            return _path_result(
                hops=len(walk),
                max_hops=hops_cap,
                ms=elapsed(),
                nodes=nodes,
                walk_edges=walk,
                start_res=src_res,
                end_res=dst_res,
            )
