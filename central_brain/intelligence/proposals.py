"""Phase 6 learning proposal apply/reject — never mutates memory content."""

from __future__ import annotations

from typing import Any

from central_brain.db.database import Database
from central_brain.embeddings.service import hybrid_weights
from central_brain.intelligence.adaptive_retrieval import clamp_proposed_weights
from central_brain.intelligence.memory import MemoryIntelligence
from central_brain.models import MemoryCandidate, User, ValidationError


def approve_learning_proposal(
    db: Database,
    proposal_id: int,
    *,
    user: User | None = None,
) -> dict[str, Any]:
    prop = db.get_learning_proposal(proposal_id, user=user)
    if prop is None:
        raise KeyError(f"Proposal {proposal_id} not found")
    if prop.status not in ("pending", "approved"):
        raise ValidationError(f"Proposal {proposal_id} is already {prop.status}")

    from central_brain.intelligence.learning_replay import check_approvable

    check_approvable(prop)
    reviewed_by = user.id if user else None
    applied: dict[str, Any] = {"policy": None, "draft": None}

    if prop.proposal_type == "ranking_adjustment":
        weights = (prop.proposed_value or {}).get("weights") or prop.proposed_value
        if not isinstance(weights, dict):
            raise ValidationError("ranking_adjustment requires weights payload")
        baseline = hybrid_weights()
        clamped = clamp_proposed_weights(baseline, {**baseline, **weights})
        policy = db.upsert_learning_policy(
            project=prop.project,
            policy_type="ranking_adjustment",
            payload={"weights": clamped},
            scope=prop.scope,
            proposal_id=prop.id,
            user=user,
        )
        applied["policy"] = policy.to_dict()

    elif prop.proposal_type == "context_adjustment":
        payload = dict(prop.proposed_value or {})
        policy = db.upsert_learning_policy(
            project=prop.project,
            policy_type="context_adjustment",
            payload=payload,
            scope=prop.scope,
            proposal_id=prop.id,
            user=user,
        )
        applied["policy"] = policy.to_dict()

    elif prop.proposal_type == "relationship_adjustment":
        link_id = (prop.proposed_value or {}).get("link_id")
        conf = (prop.proposed_value or {}).get("confidence")
        if link_id is None or conf is None:
            raise ValidationError("relationship_adjustment needs link_id and confidence")
        link = db.update_memory_link_confidence(int(link_id), float(conf), user=user)
        applied["link"] = link.to_dict()

    elif prop.proposal_type == "retrieval_policy":
        policy = db.upsert_learning_policy(
            project=prop.project,
            policy_type="retrieval_policy",
            payload=dict(prop.proposed_value or {}),
            scope=prop.scope,
            proposal_id=prop.id,
            user=user,
        )
        applied["policy"] = policy.to_dict()

    elif prop.proposal_type == "freshness_adjustment":
        # Soft signal only — store as policy metadata; does not change memory rows
        policy = db.upsert_learning_policy(
            project=prop.project,
            policy_type="freshness_adjustment",
            payload=dict(prop.proposed_value or {}),
            scope=prop.scope,
            proposal_id=prop.id,
            user=user,
        )
        applied["policy"] = policy.to_dict()

    elif prop.proposal_type == "maintenance_review":
        memory_id = (prop.proposed_value or {}).get("memory_id")
        if not memory_id and prop.target.startswith("memory:"):
            try:
                memory_id = int(prop.target.split(":", 1)[1])
            except ValueError:
                memory_id = None
        if not memory_id:
            raise ValidationError("maintenance_review requires memory_id")
        mem = db.get(int(memory_id))
        if mem is None:
            raise KeyError(f"Memory {memory_id} not found")
        # Phase 3 path only — create REVIEW draft, do not delete/rewrite
        cand = MemoryCandidate(
            content=mem.content,
            project=mem.project,
            category=mem.category,
            importance=mem.importance,
            source="ai_inferred",
            reason=f"Learning maintenance review for memory {mem.id}",
            existing_memory_id=mem.id,
        )
        decision = MemoryIntelligence(db).propose(cand, user=user)
        applied["draft"] = {
            "draft_id": decision.draft_id,
            "action": decision.action,
            "reason": decision.reason,
        }

    else:
        raise ValidationError(f"Unsupported proposal_type {prop.proposal_type}")

    updated = db.update_learning_proposal_status(
        proposal_id,
        status="applied",
        reviewed_by=reviewed_by,
        user=user,
    )
    return {"proposal": updated.to_dict(), "applied": applied}


def reject_learning_proposal(
    db: Database,
    proposal_id: int,
    *,
    user: User | None = None,
) -> dict[str, Any]:
    prop = db.get_learning_proposal(proposal_id, user=user)
    if prop is None:
        raise KeyError(f"Proposal {proposal_id} not found")
    if prop.status != "pending":
        raise ValidationError(f"Proposal {proposal_id} is already {prop.status}")
    updated = db.update_learning_proposal_status(
        proposal_id,
        status="rejected",
        reviewed_by=user.id if user else None,
        user=user,
    )
    return {"proposal": updated.to_dict()}
