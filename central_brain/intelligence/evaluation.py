"""Phase 5 memory evaluation: freshness, consistency, usage (explainable signals)."""

from __future__ import annotations

import math
import os
from datetime import datetime, timezone

from central_brain.db.database import Database
from central_brain.intelligence.memory import _has_conflict_cues, cosine_similarity
from central_brain.models import (
    STABILITY_HALF_LIFE_DAYS,
    Memory,
    MemoryEvaluationResult,
    User,
    evidence_strength,
    source_authority,
)

_VERIFICATION_QUALITY = {"verified": 1.0, "unverified": 0.6, "disputed": 0.2}


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def freshness_score(memory: Memory, *, half_life_days: float | None = None) -> float:
    """1.0 = fresh; decays with age since last verification/update. Superseded → low.

    Half-life defaults to the memory's stability (volatile 30d / moderate 180d / stable 730d).
    """
    if memory.status == "superseded":
        return 0.15
    if memory.status == "archived":
        return 0.05
    if half_life_days is None:
        half_life_days = STABILITY_HALF_LIFE_DAYS.get(memory.stability or "moderate", 180.0)
    dt = (
        _parse_ts(memory.last_verified_at)
        or _parse_ts(memory.updated_at)
        or _parse_ts(memory.created_at)
    )
    if dt is None:
        return 0.5
    age_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    # exponential half-life
    score = math.pow(0.5, age_days / max(half_life_days, 1.0))
    return max(0.05, min(1.0, score))


def usage_score(memory: Memory) -> float:
    """Map usage counters to 0–1 without requiring absolute volume."""
    retrieved = max(0, int(memory.retrieval_count or 0))
    context = max(0, int(memory.context_count or 0))
    reasoning = max(0, int(memory.reasoning_count or 0))
    useful = max(0, int(memory.useful_count or 0))
    dismissed = max(0, int(memory.dismissed_count or 0))
    positive = retrieved * 0.35 + context * 0.45 + reasoning * 0.5 + useful * 0.6
    negative = dismissed * 0.4
    raw = positive - negative
    # soft saturate
    score = 1.0 - math.exp(-raw / 3.0) if raw > 0 else 0.1
    if retrieved == 0 and context == 0 and reasoning == 0:
        score = 0.25  # unused but not punished harshly
    return max(0.0, min(1.0, score))


def quality_score(
    memory: Memory,
    *,
    freshness: float,
    consistency: float,
    usage: float,
    evidence: float | None = None,
) -> float:
    """0..1 composite: trust (evidence/source), freshness, consistency, verification, usage."""
    ev = evidence_strength(memory.evidence) if evidence is None else evidence
    trust = max(ev, source_authority(memory.source) / 40.0)
    verif = _VERIFICATION_QUALITY.get(memory.verification_status or "unverified", 0.6)
    conf = max(0.0, min(float(memory.confidence or 0.0), 1.0))
    score = (
        0.25 * trust
        + 0.20 * freshness
        + 0.20 * consistency
        + 0.15 * verif
        + 0.10 * usage
        + 0.10 * conf
    )
    return max(0.0, min(1.0, score))


class MemoryEvaluator:
    """Compute explainable evaluation signals for a memory (read-only)."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.conflict_threshold = _env_float("MEMORY_CONFLICT_THRESHOLD", 0.85)
        raw_hl = (os.environ.get("MEMORY_FRESHNESS_HALF_LIFE_DAYS") or "").strip()
        # None → per-memory stability half-life.
        self.freshness_half_life: float | None = (
            _env_float("MEMORY_FRESHNESS_HALF_LIFE_DAYS", 180.0) if raw_hl else None
        )

    def evaluate(
        self,
        memory_id: int,
        *,
        user: User | None = None,
    ) -> MemoryEvaluationResult:
        mem = self.db.get(int(memory_id))
        if mem is None:
            raise KeyError(f"Memory {memory_id} not found")
        if user is not None:
            self.db.require_project_access(user, mem.project)

        reasons: list[str] = []
        auth = source_authority(mem.source)
        fresh = freshness_score(mem, half_life_days=self.freshness_half_life)
        usage = usage_score(mem)

        conflict_ids: list[int] = []
        consistency = 1.0

        # Link-based contradicts / supersedes
        links = self.db.list_memory_links(
            memory_id=mem.id, project=mem.project, user=user, limit=50
        )
        for link in links:
            if link.status != "active":
                continue
            if link.relationship in ("contradicts", "supersedes"):
                other_id = (
                    link.to_memory_id
                    if link.from_memory_id == mem.id
                    else link.from_memory_id
                )
                other = self.db.get(other_id)
                if other is None or other.status == "archived":
                    continue
                if other.status == "active" or link.relationship == "supersedes":
                    conflict_ids.append(other_id)
                    consistency = min(consistency, 0.4)
                    reasons.append(
                        f"{link.relationship} link with #{other_id} "
                        f"(confidence {link.confidence:.2f})"
                    )

        # Heuristic content conflicts among active peers (same project, hybrid neighbors)
        if mem.status == "active":
            peers = self.db.search(
                mem.content,
                project=mem.project,
                limit=8,
                user=user,
                mode="hybrid",
            )
            try:
                mem_vec = self.db.embeddings.embed(mem.content)
            except Exception:
                mem_vec = []
            for peer in peers:
                if peer.id == mem.id or peer.status != "active":
                    continue
                try:
                    peer_vec = self.db.embeddings.embed(peer.content)
                    sim = cosine_similarity(mem_vec, peer_vec) if mem_vec else 0.0
                except Exception:
                    sim = 0.0
                if sim >= self.conflict_threshold and _has_conflict_cues(
                    mem.content, peer.content
                ):
                    if peer.id not in conflict_ids:
                        conflict_ids.append(peer.id)
                    consistency = min(consistency, 0.35)
                    reasons.append(
                        f"possible conflict with #{peer.id} "
                        f"(similarity {sim:.2f}, conflict cues)"
                    )

        is_stale = fresh < 0.35 or mem.status == "superseded"
        if is_stale:
            reasons.append("freshness low or memory superseded")
        if mem.verification_status == "disputed":
            reasons.append("verification disputed")
        if not reasons:
            reasons.append("no conflict signals; evaluation based on source and age")

        ev_strength = evidence_strength(mem.evidence)
        quality = quality_score(
            mem,
            freshness=fresh,
            consistency=consistency,
            usage=usage,
            evidence=ev_strength,
        )

        return MemoryEvaluationResult(
            memory_id=mem.id,
            importance=int(mem.importance),
            confidence=float(mem.confidence),
            authority=int(auth),
            freshness=round(fresh, 4),
            consistency=round(consistency, 4),
            usage=round(usage, 4),
            is_stale=is_stale,
            has_conflicts=bool(conflict_ids),
            reasons=reasons,
            related_conflict_ids=conflict_ids,
            evidence_strength=round(ev_strength, 4),
            stability=mem.stability or "moderate",
            verification_status=mem.verification_status or "unverified",
            quality=round(quality, 4),
        )

    def evaluate_many(
        self,
        memories: list[Memory],
        *,
        user: User | None = None,
    ) -> list[MemoryEvaluationResult]:
        return [self.evaluate(m.id, user=user) for m in memories]
