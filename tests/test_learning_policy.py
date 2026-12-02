"""Phase 6 learning policy gates."""

from __future__ import annotations

from central_brain.intelligence.learning_policy import (
    evaluate_evidence,
    learning_min_events,
)


def test_single_event_no_propose(monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_ENABLED", "true")
    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "30")
    d = evaluate_evidence(1, consistent=True)
    assert d.kind == "observe"
    assert d.min_events == 30


def test_insufficient_evidence_observe(monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "30")
    d = evaluate_evidence(10, consistent=True)
    assert d.kind == "observe"


def test_sufficient_evidence_propose(monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "30")
    d = evaluate_evidence(30, consistent=True)
    assert d.kind == "propose"


def test_inconsistent_stays_observe(monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_MIN_EVENTS", "5")
    d = evaluate_evidence(10, consistent=False)
    assert d.kind == "observe"


def test_disabled_ignore(monkeypatch):
    monkeypatch.setenv("MEMORY_LEARNING_ENABLED", "false")
    d = evaluate_evidence(100, consistent=True)
    assert d.kind == "ignore"


def test_default_min_events():
    assert learning_min_events() >= 1
