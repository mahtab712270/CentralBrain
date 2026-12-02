"""Automatic LLM enrich (event hooks + auto_safe shared path)."""

from __future__ import annotations

import pytest
from central_brain.intelligence.enrich import (
    attach_evaluations,
    enrich_context_payload,
    enrich_search_payload,
    maybe_run_reason,
)
from central_brain.intelligence.extractor import MemoryExtractor
from central_brain.intelligence.graph import run_ingest
from central_brain.intelligence.ingest_policy import clear_policy_caches
from central_brain.intelligence.llm_judge import FakeLlmExtractor, FakeLlmJudge
from central_brain.intelligence.memory import MemoryIntelligence


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


@pytest.fixture(autouse=True)
def _enrich_env(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "false")
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "false")
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "draft_only")
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "false")
    monkeypatch.setenv("MEMORY_AUTO_REASON_ON_SEARCH", "false")
    monkeypatch.setenv("MEMORY_EXTRACT_DEBOUNCE_SEC", "30")
    clear_policy_caches()
    yield
    clear_policy_caches()


def _extractor():
    return MemoryExtractor(llm=FakeLlmExtractor(fail=True))


def test_apply_auto_safe_save_commits(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "auto_safe")
    intel = MemoryIntelligence(
        db,
        llm_judge=FakeLlmJudge(
            {"action": "SAVE", "reason": "durable fact", "existing_memory_id": None}
        ),
    )
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    outcome = intel.propose_with_auto_safe(
        content="The reporting API requires tenant_id on every query.",
        project="EnrichAuto",
        category="api",
        importance=5,
        source="ai_inferred",
        user=admin,
    )
    assert outcome["auto_committed"] is True
    assert outcome.get("memory")
    live = db.list_memories(admin, project="EnrichAuto", status="active")
    assert any("tenant_id" in m.content for m in live)


def test_apply_auto_safe_update_stays_draft(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "auto_safe")
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    existing = db.save(
        project="EnrichUpd",
        category="decision",
        content="We use Redis for session cache.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    intel = MemoryIntelligence(
        db,
        llm_judge=FakeLlmJudge(
            {
                "action": "UPDATE",
                "reason": "clarify cache",
                "existing_memory_id": existing.id,
            }
        ),
    )
    outcome = intel.propose_with_auto_safe(
        content="We use Redis Cluster for session cache.",
        project="EnrichUpd",
        category="decision",
        importance=4,
        source="ai_inferred",
        user=admin,
    )
    assert outcome["auto_committed"] is False
    assert outcome.get("draft_id")
    draft = db.get_memory_draft(outcome["draft_id"], user=admin)
    assert draft is not None
    assert draft.action in ("UPDATE", "REVIEW")


def test_extract_mode_off_writes_nothing(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "off")
    clear_policy_caches()
    before_m = len(db.list_memories(admin, project="EnrichOff", status="all"))
    before_d = len(db.list_memory_drafts(admin, project="EnrichOff", status="pending"))
    result = run_ingest(
        db=db,
        user=admin,
        project="EnrichOff",
        conversation="We decided to use PostgreSQL 16 for this project.",
        extractor=_extractor(),
    )
    assert result["stop_reason"] == "ingest_complete"
    assert result.get("extraction_mode") == "off"
    assert (result.get("metadata") or {}).get("drafted", 0) == 0
    assert (result.get("metadata") or {}).get("auto_committed", 0) == 0
    assert len(db.list_memories(admin, project="EnrichOff", status="all")) == before_m
    assert (
        len(db.list_memory_drafts(admin, project="EnrichOff", status="pending"))
        == before_d
    )


def test_enrich_context_evaluations(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "true")
    mem = db.save(
        project="EnrichCtx",
        category="architecture",
        content="Services communicate via gRPC.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    memories = db.context("EnrichCtx", user=admin)
    payload = enrich_context_payload(
        db,
        memories,
        admin,
        base={"project": "EnrichCtx", "memories": [m.to_dict() for m in memories]},
    )
    assert "evaluations" in payload
    assert any(e.get("memory_id") == mem.id for e in payload["evaluations"])


def test_enrich_search_reason_fail_open(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "true")
    monkeypatch.setenv("MEMORY_AUTO_REASON_ON_SEARCH", "true")
    db.save(
        project="EnrichSearch",
        category="decision",
        content="Checkout uses Stripe for payments.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    memories = db.search(
        "What payment provider?",
        project="EnrichSearch",
        user=admin,
        mode="hybrid",
    )

    def _boom(**kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(
        "central_brain.llm.availability.llm_is_available",
        lambda **_k: True,
    )
    monkeypatch.setattr(
        "central_brain.intelligence.reasoner.run_reason",
        _boom,
    )
    payload = enrich_search_payload(
        db,
        memories,
        admin,
        project="EnrichSearch",
        query="What payment provider?",
        base={"memories": [m.to_dict() for m in memories], "mode": "hybrid"},
    )
    assert "memories" in payload
    assert payload.get("enrichment_error")
    assert payload["memories"]


def test_reason_debounce_skips_duplicate(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "true")
    monkeypatch.setenv("MEMORY_AUTO_REASON_ON_SEARCH", "true")
    monkeypatch.setenv("MEMORY_EXTRACT_DEBOUNCE_SEC", "60")
    clear_policy_caches()
    calls = {"n": 0}

    def _fake_reason(**kwargs):
        calls["n"] += 1
        return {
            "answer": "ok",
            "grounded": True,
            "confidence": 0.9,
            "supporting_memories": [],
            "errors": [],
        }

    monkeypatch.setattr(
        "central_brain.llm.availability.llm_is_available",
        lambda **_k: True,
    )
    monkeypatch.setattr(
        "central_brain.intelligence.reasoner.run_reason",
        _fake_reason,
    )
    cog1, err1 = maybe_run_reason(db, admin, "EnrichDeb", "Why postgres?")
    cog2, err2 = maybe_run_reason(db, admin, "EnrichDeb", "Why postgres?")
    assert cog1 is not None
    assert err1 is None
    assert cog2 is None  # debounced
    assert err2 is None
    assert calls["n"] == 1


def test_attach_evaluations_empty():
    class DummyDb:
        pass

    ev, err = attach_evaluations(DummyDb(), [], None)  # type: ignore[arg-type]
    assert ev == []
    assert err is None
