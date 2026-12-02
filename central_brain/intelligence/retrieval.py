"""Phase 5 relationship-aware retrieval helpers (extends Phase 2 hybrid search)."""

from __future__ import annotations

import os
from typing import Any

from central_brain.db.database import Database
from central_brain.intelligence.evaluation import MemoryEvaluator, freshness_score
from central_brain.models import Memory, User, source_authority


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def cognitive_retrieve(
    db: Database,
    query: str,
    *,
    project: str,
    user: User | None = None,
    limit: int = 10,
    expand_depth: int | None = None,
    expand_limit: int | None = None,
    record_usage: bool = True,
) -> dict[str, Any]:
    """Hybrid search + bounded relationship expansion + soft re-rank."""
    depth = expand_depth if expand_depth is not None else _env_int("MEMORY_RELATION_DEPTH", 1)
    max_related = (
        expand_limit if expand_limit is not None else _env_int("MEMORY_RELATION_EXPAND_LIMIT", 8)
    )
    base_limit = max(1, min(int(limit), 50))
    from central_brain.intelligence.adaptive_retrieval import resolve_context_limit

    base_limit = resolve_context_limit(db, project, default=base_limit, user=user)

    seeds = db.search(query, project=project, limit=base_limit, user=user, mode="hybrid")
    if record_usage and seeds:
        db.record_memory_usage([m.id for m in seeds], event="retrieved", user=user)

    by_id: dict[int, Memory] = {m.id: m for m in seeds}
    expansions: list[dict[str, Any]] = []
    for seed in seeds:
        related = db.find_related_memories(
            seed.id,
            depth=depth,
            limit=max_related,
            user=user,
            relationships=["supports", "depends_on", "derived_from", "related_to", "supersedes"],
        )
        for mem, link in related:
            if mem.id not in by_id:
                by_id[mem.id] = mem
            expansions.append(
                {
                    "seed_id": seed.id,
                    "memory_id": mem.id,
                    "relationship": link.relationship,
                    "link_confidence": link.confidence,
                    "direction": "out" if link.from_memory_id == seed.id else "in",
                }
            )

    # Soft re-rank: prefer active, high authority, fresh, not contradicted-only
    evaluator = MemoryEvaluator(db)

    def _score(m: Memory) -> float:
        auth = source_authority(m.source) / 40.0
        fresh = freshness_score(m)
        status_boost = 1.0 if m.status == "active" else 0.2
        imp = m.importance / 5.0
        conf = float(m.confidence)
        # demote if directly superseded
        demote = 0.0
        if m.status == "superseded":
            demote = 0.5
        return status_boost * (0.25 * auth + 0.2 * fresh + 0.25 * imp + 0.2 * conf) - demote

    ranked = sorted(by_id.values(), key=_score, reverse=True)[: base_limit + max_related]

    conflicts: list[dict[str, Any]] = []
    for m in ranked:
        if m.status != "active":
            continue
        ev = evaluator.evaluate(m.id, user=user)
        if ev.has_conflicts:
            conflicts.append(
                {
                    "memory_id": m.id,
                    "conflict_ids": ev.related_conflict_ids,
                    "reasons": ev.reasons[:3],
                }
            )

    return {
        "query": query,
        "project": project,
        "memories": [m.to_dict() for m in ranked],
        "seed_ids": [m.id for m in seeds],
        "expansions": expansions,
        "conflicts": conflicts,
    }
