"""Phase 6 adaptive retrieval weights."""

from __future__ import annotations

from central_brain.embeddings.service import hybrid_weights
from central_brain.intelligence.adaptive_retrieval import (
    clamp_proposed_weights,
    resolve_hybrid_weights,
)
from central_brain.intelligence.proposals import approve_learning_proposal


def test_resolve_falls_back_to_env(db, admin_user):
    w = resolve_hybrid_weights(db, "NoPolicyYet", user=admin_user)
    assert set(w.keys()) == set(hybrid_weights().keys())


def test_project_specific_adaptation(db, admin_user, monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "5")
    project = "AdaptA"
    baseline = hybrid_weights()
    proposed = dict(baseline)
    proposed["semantic"] = min(0.9, baseline["semantic"] + 0.1)
    prop = db.create_learning_proposal(
        project=project,
        proposal_type="ranking_adjustment",
        target="hybrid_weights",
        current_value={"weights": baseline},
        proposed_value={"weights": proposed},
        evidence_count=50,
        confidence=0.9,
        user=admin_user,
    )
    approve_learning_proposal(db, prop.id, user=admin_user)
    w_a = resolve_hybrid_weights(db, project, user=admin_user)
    w_b = resolve_hybrid_weights(db, "AdaptB", user=admin_user)
    assert abs(w_a["semantic"] - w_b["semantic"]) > 0.01
    # Other project still env defaults
    assert abs(w_b["semantic"] - baseline["semantic"]) < 0.001


def test_clamp_respects_max_delta(monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_MAX_WEIGHT_DELTA", "0.15")
    baseline = hybrid_weights()
    wild = {**baseline, "semantic": 0.99, "keyword": 0.01}
    clamped = clamp_proposed_weights(baseline, wild)
    assert abs(clamped["semantic"] - baseline["semantic"]) <= 0.16


def test_single_event_cannot_activate_via_policy(monkeypatch):
    from central_brain.intelligence.learning_policy import evaluate_evidence

    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "30")
    assert evaluate_evidence(1).kind != "propose"
