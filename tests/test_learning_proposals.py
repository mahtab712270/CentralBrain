"""Phase 6 learning proposals approve/reject."""

from __future__ import annotations

import pytest
from central_brain.embeddings.service import hybrid_weights
from central_brain.intelligence.adaptive_retrieval import resolve_hybrid_weights
from central_brain.intelligence.learning_engine import run_aggregation
from central_brain.intelligence.proposals import (
    approve_learning_proposal,
    reject_learning_proposal,
)
from central_brain.models import ValidationError


def test_proposal_create_reject(db, admin_user):
    baseline = hybrid_weights()
    prop = db.create_learning_proposal(
        project="PropProj",
        proposal_type="ranking_adjustment",
        target="hybrid_weights",
        current_value={"weights": baseline},
        proposed_value={"weights": {**baseline, "keyword": 0.45}},
        evidence_count=40,
        confidence=0.8,
        user=admin_user,
    )
    assert prop.status == "pending"
    rejected = reject_learning_proposal(db, prop.id, user=admin_user)
    assert rejected["proposal"]["status"] == "rejected"
    w = resolve_hybrid_weights(db, "PropProj", user=admin_user)
    assert abs(w["keyword"] - baseline["keyword"]) < 0.001


def test_proposal_approve_applies_policy(db, admin_user):
    baseline = hybrid_weights()
    proposed = {**baseline, "semantic": min(0.85, baseline["semantic"] + 0.12)}
    prop = db.create_learning_proposal(
        project="PropApply",
        proposal_type="ranking_adjustment",
        target="hybrid_weights",
        current_value={"weights": baseline},
        proposed_value={"weights": proposed},
        evidence_count=87,
        confidence=0.91,
        metrics={"useful_rate": 0.82},
        user=admin_user,
    )
    result = approve_learning_proposal(db, prop.id, user=admin_user)
    assert result["proposal"]["status"] == "applied"
    assert result["applied"]["policy"] is not None
    w = resolve_hybrid_weights(db, "PropApply", user=admin_user)
    assert w["semantic"] > baseline["semantic"] - 0.001


def test_cannot_create_content_mutation_proposal(db, admin_user):
    with pytest.raises(ValidationError):
        db.create_learning_proposal(
            project="PropBad",
            proposal_type="ranking_adjustment",
            target="memory_content:1",
            current_value={},
            proposed_value={"content": "evil rewrite"},
            evidence_count=100,
            confidence=0.9,
            user=admin_user,
        )


def test_aggregation_insufficient_no_ranking_proposal(db, admin_user, monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "30")
    monkeypatch.setenv("MEMORY_LEARNING_ENABLED", "true")
    project = "AggLow"
    mem = db.save(
        content="Aggregation stub fact",
        project=project,
        category="architecture",
        importance=3,
        source="ai_inferred",
        user=admin_user,
    )
    db.record_experience_event(
        project=project,
        event_type="feedback_useful",
        source="explicit",
        memory_id=mem.id,
        user=admin_user,
    )
    out = run_aggregation(db, project, user=admin_user)
    ranking = out.get("ranking") or {}
    decision = (ranking.get("decision") or {}).get("kind")
    assert decision in ("observe", "ignore")
    pending = db.list_learning_proposals(project, status="pending", user=admin_user)
    ranking_pending = [p for p in pending if p.proposal_type == "ranking_adjustment"]
    assert ranking_pending == []


def test_developer_confirmed_protected_on_maintenance_approve(db, admin_user):
    mem = db.save(
        content="Trusted architecture decision",
        project="AuthLearn",
        category="decision",
        importance=5,
        source="developer_confirmed",
        user=admin_user,
    )
    prop = db.create_learning_proposal(
        project="AuthLearn",
        proposal_type="maintenance_review",
        target=f"memory:{mem.id}",
        current_value={"evidence_score": 0.2},
        proposed_value={"action": "phase3_review", "memory_id": mem.id},
        evidence_count=40,
        confidence=0.7,
        user=admin_user,
    )
    result = approve_learning_proposal(db, prop.id, user=admin_user)
    refreshed = db.get(mem.id)
    assert refreshed.content == mem.content
    assert refreshed.source == "developer_confirmed"
    assert result["applied"].get("draft") is not None
