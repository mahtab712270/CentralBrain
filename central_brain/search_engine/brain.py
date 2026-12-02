"""Scoped Memory brain graph for Search Engine results (seed + 1-hop links)."""

from __future__ import annotations

from typing import Any

from central_brain.db.database import Database
from central_brain.models import ForbiddenError, User, validate_project


def _snippet(content: str, n: int = 60) -> str:
    text = (content or "").strip().replace("\n", " ")
    if len(text) <= n:
        return text or ""
    return text[:n] + "…"


def build_result_brain(
    db: Database,
    *,
    user: User | None,
    project: str,
    seed_ids: list[int],
    expand_hops: int = 1,
    limit: int = 80,
) -> dict[str, Any]:
    """Build a small memory graph around supporting memory IDs."""
    project = validate_project(project)
    if user is None:
        raise ForbiddenError("Authentication required")
    db.require_project_access(user, project)
    expand_hops = max(0, min(int(expand_hops), 2))
    limit = max(1, min(int(limit), 200))

    seeds: list[int] = []
    seen: set[int] = set()
    for raw in seed_ids or []:
        try:
            mid = int(raw)
        except (TypeError, ValueError):
            continue
        if mid > 0 and mid not in seen:
            seen.add(mid)
            seeds.append(mid)

    node_ids: set[int] = set(seeds)
    if expand_hops and seeds:
        frontier = set(seeds)
        for _ in range(expand_hops):
            if not frontier or len(node_ids) >= limit:
                break
            next_frontier: set[int] = set()
            for mid in list(frontier):
                links = db.list_memory_links(
                    memory_id=mid, project=project, user=user, limit=100
                )
                for link in links:
                    for other in (link.from_memory_id, link.to_memory_id):
                        oid = int(other)
                        if oid in node_ids:
                            continue
                        if len(node_ids) >= limit:
                            break
                        node_ids.add(oid)
                        next_frontier.add(oid)
            frontier = next_frontier

    seed_set = set(seeds)
    nodes: list[dict[str, Any]] = []
    for mid in sorted(node_ids):
        mem = db.get(mid)
        if mem is None or mem.project != project or mem.status != "active":
            continue
        label = _snippet(mem.content) or f"#{mem.id}"
        nodes.append(
            {
                "id": int(mem.id),
                "label": label,
                "category": mem.category,
                "importance": int(mem.importance),
                "seed": int(mem.id) in seed_set,
            }
        )

    included = {int(n["id"]) for n in nodes}
    edges: list[dict[str, Any]] = []
    edge_seen: set[int] = set()
    for mid in list(included):
        links = db.list_memory_links(
            memory_id=mid, project=project, user=user, limit=100
        )
        for link in links:
            lid = int(link.id)
            if lid in edge_seen:
                continue
            a = int(link.from_memory_id)
            b = int(link.to_memory_id)
            if a not in included or b not in included:
                continue
            edge_seen.add(lid)
            edges.append(
                {
                    "id": lid,
                    "from": a,
                    "to": b,
                    "relationship": link.relationship,
                    "confidence": float(link.confidence),
                }
            )

    return {
        "project": project,
        "nodes": nodes,
        "edges": edges,
        "metadata": {
            "seed_count": len(seeds),
            "node_count": len(nodes),
            "edge_count": len(edges),
            "expand_hops": expand_hops,
            "limit": limit,
        },
    }
