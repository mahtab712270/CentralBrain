"""Human-gated memory store pruning: plan candidates, archive only on explicit apply."""

from __future__ import annotations

import logging
from typing import Any

from central_brain.db.database import Database
from central_brain.intelligence.evaluation import MemoryEvaluator, _parse_ts
from central_brain.models import Memory, MemoryEvaluationResult, User

logger = logging.getLogger(__name__)

STALE_FRESHNESS = 0.35
LOW_USAGE = 0.25
LOW_IMPORTANCE = 2
PROTECTED_IMPORTANCE = 4


def is_protected(memory: Memory) -> bool:
    """developer_confirmed and importance >= 4 are never pruned."""
    return memory.source == "developer_confirmed" or int(memory.importance) >= PROTECTED_IMPORTANCE


def _newer(a: Memory, b: Memory) -> bool:
    ta = _parse_ts(a.updated_at) or _parse_ts(a.created_at)
    tb = _parse_ts(b.updated_at) or _parse_ts(b.created_at)
    if ta is None or tb is None:
        return False
    return ta > tb


def _prune_reasons(
    db: Database, mem: Memory, ev: MemoryEvaluationResult
) -> list[str]:
    reasons: list[str] = []
    if ev.is_stale or ev.freshness < STALE_FRESHNESS:
        reasons.append(f"stale (freshness {ev.freshness:.2f} < {STALE_FRESHNESS})")
    if ev.usage <= LOW_USAGE and mem.importance <= LOW_IMPORTANCE:
        reasons.append(
            f"low value (usage {ev.usage:.2f} <= {LOW_USAGE}, importance {mem.importance})"
        )
    if ev.has_conflicts:
        for other_id in ev.related_conflict_ids:
            other = db.get(int(other_id))
            if other is not None and other.status == "active" and _newer(other, mem):
                reasons.append(f"conflicts with newer active memory #{other.id}")
                break
    return reasons


def _active_memories(
    db: Database, project: str, user: User | None, limit: int
) -> list[Memory]:
    if user is not None:
        return db.list_memories(
            user,
            project=project,
            status="active",
            limit=limit,
            order_by="updated_at",
            order_dir="asc",
        )
    mems = db.context(project, limit=50, user=None)
    mems.sort(key=lambda m: (m.updated_at or "", m.id))
    return mems[:limit]


def plan_prune(
    db: Database,
    project: str,
    *,
    user: User | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Read-only: list archive candidates (oldest active memories first) with reasons."""
    project = (project or "").strip()
    if user is not None:
        db.require_project_access(user, project)
    limit = max(1, min(int(limit), 100))

    memories = _active_memories(db, project, user, limit)
    evaluator = MemoryEvaluator(db)
    candidates: list[dict[str, Any]] = []
    protected: list[int] = []
    errors: list[str] = []
    for mem in memories:
        if is_protected(mem):
            protected.append(int(mem.id))
            continue
        try:
            ev = evaluator.evaluate(mem.id, user=user)
        except Exception as exc:
            logger.warning("prune evaluate #%s failed: %s", mem.id, type(exc).__name__)
            errors.append(f"#{mem.id}:{type(exc).__name__}")
            continue
        reasons = _prune_reasons(db, mem, ev)
        if not reasons:
            continue
        candidates.append(
            {
                "memory_id": mem.id,
                "category": mem.category,
                "importance": mem.importance,
                "source": mem.source,
                "content": (mem.content or "")[:200],
                "updated_at": mem.updated_at,
                "reasons": reasons,
                "evaluation": {
                    "freshness": ev.freshness,
                    "usage": ev.usage,
                    "consistency": ev.consistency,
                    "authority": ev.authority,
                    "is_stale": ev.is_stale,
                    "has_conflicts": ev.has_conflicts,
                },
            }
        )
    out: dict[str, Any] = {
        "project": project,
        "scanned": len(memories),
        "candidates": candidates,
        "protected_ids": protected,
    }
    if errors:
        out["errors"] = errors
    return out


def apply_prune(
    db: Database,
    candidates: list[dict[str, Any]],
    *,
    user: User | None = None,
) -> dict[str, Any]:
    """
    Archive the given candidates (status=archived only; never delete, never edit
    content/importance/links). Protected rows are re-checked and skipped.
    Restore with memory_update(memory_id, status="active").
    """
    archived: list[int] = []
    skipped: list[dict[str, Any]] = []
    for cand in candidates:
        mid = int(cand.get("memory_id") or 0)
        mem = db.get(mid) if mid > 0 else None
        if mem is None:
            skipped.append({"memory_id": mid, "reason": "not found"})
            continue
        if user is not None:
            db.require_project_access(user, mem.project)
        if is_protected(mem):
            skipped.append({"memory_id": mid, "reason": "protected"})
            continue
        if mem.status != "active":
            skipped.append({"memory_id": mid, "reason": f"status is {mem.status}"})
            continue
        db.update(mid, status="archived", user=user)
        reasons = cand.get("reasons") or []
        evaluation = cand.get("evaluation") or {}
        reason = "Pruned (archived): " + "; ".join(str(r) for r in reasons)
        if evaluation:
            reason += " | eval " + ", ".join(
                f"{k}={evaluation[k]}" for k in sorted(evaluation)
            )
        db.record_memory_decision(
            project=mem.project,
            candidate_content=mem.content,
            candidate_source=mem.source,
            action="ARCHIVE",
            reason=reason,
            confidence=None,
            existing_memory_id=mid,
            resulting_memory_id=mid,
            user_id=user.id if user else None,
        )
        archived.append(mid)
    return {
        "archived_ids": archived,
        "skipped": skipped,
        "restore_hint": 'memory_update(memory_id, status="active")',
    }


def prune_project(
    db: Database,
    project: str,
    *,
    user: User | None = None,
    limit: int = 30,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Plan candidates; archive them only when dry_run is False."""
    plan = plan_prune(db, project, user=user, limit=limit)
    plan["dry_run"] = bool(dry_run)
    if dry_run:
        return plan
    plan["applied"] = apply_prune(db, plan["candidates"], user=user)
    return plan
