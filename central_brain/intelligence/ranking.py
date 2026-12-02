"""Relevance-first ranking: Reciprocal Rank Fusion + bounded trust multipliers.

rrf     = w_kw / (k + rank_kw) + w_sem / (k + rank_sem)
final   = rrf * verification * evidence * freshness + importance * 1e-5

Relevance decides the order; the multipliers can only demote (0.7–1.0 each), so
an irrelevant memory cannot outrank a relevant one just by being important.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timezone
from typing import Any, Optional

from central_brain.models import (
    SOURCE_AUTHORITY,
    STABILITY_HALF_LIFE_DAYS,
    Memory,
    evidence_authority,
    evidence_strength,
)

RANKERS = frozenset({"rrf", "legacy", "r2"})
DEFAULT_RANKER = "r2"
RRF_K = 60

VERIFICATION_MULTIPLIER: dict[str, float] = {
    "verified": 1.0,
    "unverified": 0.92,
    "disputed": 0.85,
}

IMPORTANCE_TIE_BREAK = 1e-5


def rrf_k() -> int:
    """Smaller k sharpens rank differences; tune with the eval lab."""
    try:
        return max(1, int(os.environ.get("MEMORY_RRF_K") or RRF_K))
    except ValueError:
        return RRF_K


def ranker_name(override: str | None = None) -> str:
    """Active ranker. Default ``r2`` since 3.5.0 (eval gate passed); ``MEMORY_RANKER=rrf`` reverts."""
    value = (override or os.environ.get("MEMORY_RANKER") or DEFAULT_RANKER).strip().lower()
    return value if value in RANKERS else DEFAULT_RANKER


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def age_days(mem: Memory, now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    ref = _parse_ts(mem.last_verified_at) or _parse_ts(mem.updated_at) or _parse_ts(mem.created_at)
    if ref is None:
        return 0.0
    return max(0.0, (now - ref).total_seconds() / 86400.0)


def freshness(mem: Memory, now: datetime | None = None) -> float:
    """0..1 — exponential decay with a half-life chosen by stability."""
    half_life = STABILITY_HALF_LIFE_DAYS.get(mem.stability or "moderate", 180.0)
    return 0.5 ** (age_days(mem, now) / half_life)


def verification_multiplier(mem: Memory) -> float:
    return VERIFICATION_MULTIPLIER.get(mem.verification_status or "unverified", 0.92)


def trust_strength(mem: Memory) -> float:
    """0..1 — best of attached evidence and the memory's own source authority."""
    return max(
        evidence_strength(mem.evidence),
        SOURCE_AUTHORITY.get(mem.source, 0) / 40.0,
    )


def evidence_multiplier(mem: Memory) -> float:
    conf = max(0.0, min(float(mem.confidence or 0.0), 1.0))
    return 0.8 + 0.2 * (0.5 * trust_strength(mem) + 0.5 * conf)


def freshness_multiplier(mem: Memory, now: datetime | None = None) -> float:
    return 0.7 + 0.3 * freshness(mem, now)


def _reasons(
    mem: Memory,
    kw_rank: int | None,
    sem_rank: int | None,
    sem_sim: float | None,
    now: datetime,
) -> list[str]:
    out: list[str] = []
    if kw_rank is not None:
        out.append(f"keyword match (rank {kw_rank})")
    if sem_rank is not None:
        sim = f", similarity {sem_sim:.2f}" if sem_sim is not None else ""
        out.append(f"semantic match (rank {sem_rank}{sim})")
    if mem.verification_status == "verified":
        out.append("verified")
    elif mem.verification_status == "disputed":
        out.append("disputed — demoted")
    if mem.source == "developer_confirmed":
        out.append("developer confirmed")
    best = evidence_authority(mem.evidence)
    if best:
        kinds = sorted({str(e.get("kind")) for e in mem.evidence or []})
        out.append(f"evidence: {', '.join(kinds)}")
    days = age_days(mem, now)
    if days < 1:
        out.append("updated today")
    else:
        out.append(f"updated {int(days)}d ago ({mem.stability or 'moderate'})")
    if mem.scope:
        out.append(f"scope: {mem.scope}")
    return out


def explain(
    mem: Memory,
    *,
    ranker: str,
    score: float,
    kw_rank: int | None = None,
    sem_rank: int | None = None,
    sem_sim: float | None = None,
    rrf: float | None = None,
    multipliers: dict[str, float] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "ranker": ranker,
        "score": round(score, 6),
        "keyword_rank": kw_rank,
        "semantic_rank": sem_rank,
        "reasons": _reasons(mem, kw_rank, sem_rank, sem_sim, now),
    }
    if sem_sim is not None:
        payload["semantic_similarity"] = round(sem_sim, 4)
    if rrf is not None:
        payload["rrf"] = round(rrf, 6)
    if multipliers:
        payload["multipliers"] = {k: round(v, 4) for k, v in multipliers.items()}
    return payload


def rrf_rank(
    candidates: dict[int, Memory],
    kw_order: list[int],
    sem_order: list[int],
    weights: dict[str, float],
    *,
    sem_sims: dict[int, float] | None = None,
    k: int | None = None,
    now: datetime | None = None,
) -> list[Memory]:
    """Fuse keyword + semantic rank lists; attach a `why` payload to each memory."""
    now = now or datetime.now(timezone.utc)
    k = k or rrf_k()
    sem_sims = sem_sims or {}
    w_kw = max(0.0, float(weights.get("keyword", 0.35)))
    w_sem = max(0.0, float(weights.get("semantic", 0.40)))
    if w_kw + w_sem <= 0:
        w_kw = w_sem = 0.5
    kw_pos = {mid: i + 1 for i, mid in enumerate(kw_order)}
    sem_pos = {mid: i + 1 for i, mid in enumerate(sem_order)}

    scored: list[tuple[float, Memory]] = []
    for mid, mem in candidates.items():
        kr = kw_pos.get(mid)
        sr = sem_pos.get(mid)
        rrf = 0.0
        if kr is not None:
            rrf += w_kw / (k + kr)
        if sr is not None:
            rrf += w_sem / (k + sr)
        mults = {
            "verification": verification_multiplier(mem),
            "evidence": evidence_multiplier(mem),
            "freshness": freshness_multiplier(mem, now),
        }
        final = rrf * math.prod(mults.values()) + mem.importance * IMPORTANCE_TIE_BREAK
        mem.why = explain(
            mem,
            ranker="rrf",
            score=final,
            kw_rank=kr,
            sem_rank=sr,
            sem_sim=sem_sims.get(mid),
            rrf=rrf,
            multipliers=mults,
            now=now,
        )
        scored.append((final, mem))
    scored.sort(key=lambda x: (-x[0], -x[1].importance, x[1].id))
    return [m for _, m in scored]


def legacy_rank(
    candidates: dict[int, Memory],
    kw_scores: dict[int, float],
    sem_scores: dict[int, float],
    weights: dict[str, float],
    *,
    now: datetime | None = None,
) -> list[Memory]:
    """Pre-2.0 weighted sum of min-max keyword/semantic + importance/confidence/recency."""
    now = now or datetime.now(timezone.utc)

    def _minmax(vals: dict[int, float]) -> dict[int, float]:
        if not vals:
            return {}
        lo, hi = min(vals.values()), max(vals.values())
        if hi <= lo:
            return {key: 1.0 for key in vals}
        return {key: (v - lo) / (hi - lo) for key, v in vals.items()}

    def _recency(updated_at: str) -> float:
        dt = _parse_ts(updated_at)
        if dt is None:
            return 0.5
        days = max(0.0, (now - dt).total_seconds() / 86400.0)
        return math.exp(-days / 30.0)

    kw_n = _minmax(kw_scores)
    sem_n = _minmax(sem_scores)
    kw_order = sorted(kw_scores, key=lambda i: -kw_scores[i])
    sem_order = sorted(sem_scores, key=lambda i: -sem_scores[i])
    kw_pos = {mid: i + 1 for i, mid in enumerate(kw_order)}
    sem_pos = {mid: i + 1 for i, mid in enumerate(sem_order)}

    scored: list[tuple[float, Memory]] = []
    for mid, mem in candidates.items():
        imp = min(mem.importance / 5.0, 0.85)
        conf = max(0.0, min(float(mem.confidence), 1.0))
        final = (
            kw_n.get(mid, 0.0) * weights.get("keyword", 0.35)
            + sem_n.get(mid, 0.0) * weights.get("semantic", 0.40)
            + imp * weights.get("importance", 0.10)
            + conf * weights.get("confidence", 0.05)
            + _recency(mem.updated_at) * weights.get("recency", 0.10)
        )
        mem.why = explain(
            mem,
            ranker="legacy",
            score=final,
            kw_rank=kw_pos.get(mid),
            sem_rank=sem_pos.get(mid),
            sem_sim=sem_scores.get(mid),
            now=now,
        )
        scored.append((final, mem))
    scored.sort(key=lambda x: (-x[0], -x[1].importance, x[1].id))
    return [m for _, m in scored]


def annotate_single_list(
    memories: list[Memory], mode: str, *, sem_sims: dict[int, float] | None = None
) -> list[Memory]:
    """Attach a minimal `why` for keyword-only / semantic-only results."""
    now = datetime.now(timezone.utc)
    sem_sims = sem_sims or {}
    for i, mem in enumerate(memories):
        mem.why = explain(
            mem,
            ranker=mode,
            score=1.0 / (RRF_K + i + 1),
            kw_rank=i + 1 if mode == "keyword" else None,
            sem_rank=i + 1 if mode == "semantic" else None,
            sem_sim=sem_sims.get(int(mem.id)) if mode == "semantic" else None,
            now=now,
        )
    return memories
