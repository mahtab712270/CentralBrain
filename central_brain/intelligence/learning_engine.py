"""Phase 6 learning engine — aggregate experience → profiles / candidates."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from central_brain.db.database import Database, utc_now
from central_brain.embeddings.service import hybrid_weights
from central_brain.intelligence.adaptive_retrieval import (
    clamp_proposed_weights,
    propose_weight_adjustment,
    score_signal_usefulness,
)
from central_brain.intelligence.learning_policy import (
    evaluate_evidence,
    learning_enabled,
    learning_min_events,
    policy_snapshot,
)
from central_brain.models import MemoryLearningProfile, User


def _rate(num: float, den: float) -> float:
    if den <= 0:
        return 0.0
    return max(0.0, min(1.0, num / den))


def aggregate_memory_profiles(
    db: Database,
    project: str,
    *,
    user: User | None = None,
) -> list[MemoryLearningProfile]:
    """Rebuild derived learning profiles from experience events (not memory content)."""
    events = db.list_experience_events(project, limit=500, user=user)
    by_mem: dict[int, list[Any]] = defaultdict(list)
    for ev in events:
        if ev.memory_id:
            by_mem[int(ev.memory_id)].append(ev)

    profiles: list[MemoryLearningProfile] = []
    now = utc_now()
    for mid, mem_events in by_mem.items():
        mem = db.get(mid)
        if mem is None or mem.project != project:
            continue
        types = [e.event_type for e in mem_events]
        retrieved = types.count("memory_retrieved") + types.count("memory_context_used")
        useful = types.count("feedback_useful") + types.count("memory_confirmed")
        rejected = (
            types.count("feedback_not_useful")
            + types.count("feedback_irrelevant")
            + types.count("memory_rejected")
        )
        confirmed = types.count("memory_confirmed") + types.count("draft_confirmed")
        corrections = (
            types.count("feedback_incorrect")
            + types.count("feedback_outdated")
            + types.count("answer_corrected")
        )
        conflicts = types.count("conflict_detected")
        reasoning = types.count("memory_supported_answer")
        reason_ok = types.count("reasoning_success")
        labeled = useful + rejected
        total = max(len(mem_events), 1)
        usefulness = _rate(useful, labeled) if labeled else _rate(reasoning, retrieved or 1)
        rejection = _rate(rejected, labeled) if labeled else 0.0
        confirmation = _rate(confirmed, total)
        correction = _rate(corrections, total)
        conflict = _rate(conflicts, total)
        support = _rate(reasoning + reason_ok, retrieved or total)
        # evidence_score: derived signal only — does not overwrite memories.confidence
        evidence = 0.5
        evidence += 0.25 * usefulness
        evidence -= 0.25 * rejection
        evidence -= 0.15 * correction
        evidence -= 0.1 * conflict
        evidence += 0.15 * support
        evidence = max(0.05, min(0.95, evidence))
        # freshness_signal soft: more corrections/stale → lower
        stale = types.count("memory_marked_stale") + types.count("feedback_outdated")
        freshness = max(0.05, min(1.0, 1.0 - _rate(stale + corrections, total) * 0.8))

        profile = MemoryLearningProfile(
            memory_id=mid,
            project=project,
            retrieval_frequency=retrieved,
            usefulness_rate=usefulness,
            rejection_rate=rejection,
            confirmation_rate=confirmation,
            correction_rate=correction,
            conflict_rate=conflict,
            freshness_signal=freshness,
            reasoning_support_rate=support,
            evidence_score=evidence,
            updated_at=now,
        )
        db.upsert_learning_profile(profile, user=user)
        profiles.append(profile)
    return profiles


def propose_ranking_from_events(
    db: Database,
    project: str,
    *,
    user: User | None = None,
) -> dict[str, Any]:
    """Maybe create a pending ranking_adjustment proposal from aggregate usefulness."""
    if not learning_enabled():
        return {"decision": "ignore", "reason": "learning disabled"}

    counts = db.learning_status_counts(project, user=user)
    by_type = counts.get("events_by_type") or {}
    usefulness = score_signal_usefulness(by_type)
    sample = int(usefulness.get("sample_size") or 0)
    decision = evaluate_evidence(sample, consistent=True)
    result: dict[str, Any] = {
        "decision": decision.to_dict(),
        "usefulness": usefulness,
        "policy": policy_snapshot(),
    }
    if decision.kind != "propose":
        return result

    rate = usefulness.get("useful_rate")
    if rate is None:
        return result

    baseline = hybrid_weights()
    current_policy = db.get_active_learning_policy(
        project, "ranking_adjustment", user=user
    )
    if current_policy and isinstance(current_policy.payload.get("weights"), dict):
        current = {**baseline, **current_policy.payload["weights"]}
    else:
        current = dict(baseline)

    # Heuristic: low usefulness → try more keyword; high → lean semantic
    prefer_keyword = rate < 0.45
    prefer_semantic = rate >= 0.7
    if not prefer_keyword and not prefer_semantic:
        result["skipped"] = "useful rate mid-range; no ranking shift"
        return result

    proposed = propose_weight_adjustment(
        current,
        prefer_semantic=prefer_semantic,
        prefer_keyword=prefer_keyword,
    )
    proposed = clamp_proposed_weights(baseline, proposed)
    if proposed == _normalize_cmp(current):
        result["skipped"] = "proposed equals current"
        return result

    improvement = None
    if rate is not None:
        improvement = round((rate - 0.5) * 100, 1)

    prop = db.create_learning_proposal(
        project=project,
        proposal_type="ranking_adjustment",
        target="hybrid_weights",
        current_value={"weights": _normalize_cmp(current)},
        proposed_value={"weights": proposed},
        evidence_count=sample,
        confidence=min(0.95, 0.5 + sample / (sample + learning_min_events())),
        metrics={
            "useful_rate": rate,
            "estimated_improvement_pct": improvement,
            "baseline_weights": baseline,
        },
        user=user,
    )
    result["proposal"] = prop.to_dict()
    return result


def _normalize_cmp(weights: dict[str, float]) -> dict[str, float]:
    keys = ("keyword", "semantic", "importance", "confidence", "recency")
    out = {k: float(weights.get(k, 0.0)) for k in keys}
    total = sum(out.values()) or 1.0
    return {k: round(v / total, 6) for k, v in out.items()}


def propose_maintenance_reviews(
    db: Database,
    project: str,
    *,
    user: User | None = None,
) -> list[dict[str, Any]]:
    """High correction/conflict/stale profiles → maintenance_review proposals (not deletes)."""
    profiles = db.list_learning_profiles(project, limit=100, user=user)
    created: list[dict[str, Any]] = []
    min_e = learning_min_events()
    for p in profiles:
        evidence = max(
            p.retrieval_frequency,
            int(p.correction_rate * 20),
            int(p.conflict_rate * 20),
        )
        decision = evaluate_evidence(
            max(evidence, int((p.correction_rate + p.conflict_rate) * min_e)),
            consistent=p.correction_rate >= 0.3 or p.conflict_rate >= 0.3 or p.freshness_signal < 0.35,
        )
        if decision.kind != "propose":
            continue
        if p.correction_rate < 0.25 and p.conflict_rate < 0.25 and p.freshness_signal >= 0.35:
            continue
        prop = db.create_learning_proposal(
            project=project,
            proposal_type="maintenance_review",
            target=f"memory:{p.memory_id}",
            current_value={
                "evidence_score": p.evidence_score,
                "freshness_signal": p.freshness_signal,
            },
            proposed_value={"action": "phase3_review", "memory_id": p.memory_id},
            evidence_count=max(evidence, min_e),
            confidence=min(0.9, 0.4 + p.correction_rate + p.conflict_rate),
            metrics={
                "correction_rate": p.correction_rate,
                "conflict_rate": p.conflict_rate,
                "freshness_signal": p.freshness_signal,
            },
            user=user,
        )
        created.append(prop.to_dict())
    return created


def run_aggregation(
    db: Database,
    project: str,
    *,
    user: User | None = None,
) -> dict[str, Any]:
    """Full aggregation pass: profiles + optional proposals."""
    profiles = aggregate_memory_profiles(db, project, user=user)
    ranking = propose_ranking_from_events(db, project, user=user)
    maintenance = propose_maintenance_reviews(db, project, user=user)
    return {
        "project": project,
        "profiles_updated": len(profiles),
        "ranking": ranking,
        "maintenance_proposals": maintenance,
        "status": db.learning_status_counts(project, user=user),
        "policy": policy_snapshot(),
    }
