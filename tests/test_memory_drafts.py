"""Draft propose → confirm / reject lifecycle (FakeLlmJudge)."""

from __future__ import annotations

import json

import pytest
from central_brain.intelligence.llm_judge import FakeLlmJudge
from central_brain.intelligence.memory import MemoryIntelligence
from central_brain.models import ValidationError


@pytest.fixture()
def admin(db, admin_token):
    user = db.get_user_by_token(admin_token)
    assert user is not None
    return user


def test_propose_creates_pending_draft(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    fake = FakeLlmJudge(
        {
            "action": "SAVE",
            "reason": "novel stock rule",
            "existing_memory_id": None,
        }
    )
    intel = MemoryIntelligence(db, llm_judge=fake)
    decision = intel.propose(
        content="DBL invoices must settle within T+2 business days.",
        project="DraftProj",
        category="business_rule",
        importance=4,
        source="ai_inferred",
        user=admin,
    )
    assert decision.draft_id is not None
    assert decision.action == "SAVE"
    assert fake.calls
    draft = db.get_memory_draft(decision.draft_id, user=admin)
    assert draft is not None
    assert draft.status == "pending"
    # no live memory yet for that content via blind list — confirm writes
    before = len(db.list_memories(admin, project="DraftProj", status="active"))
    result = intel.confirm_draft(decision.draft_id, user=admin)
    assert result["wrote"] is True
    after = len(db.list_memories(admin, project="DraftProj", status="active"))
    assert after == before + 1
    refreshed = db.get_memory_draft(decision.draft_id, user=admin)
    assert refreshed is not None
    assert refreshed.status == "confirmed"


def test_reject_draft_no_memory(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    fake = FakeLlmJudge({"action": "SAVE", "reason": "x", "existing_memory_id": None})
    intel = MemoryIntelligence(db, llm_judge=fake)
    decision = intel.propose(
        content="Temporary proposal that should be rejected as a draft only.",
        project="DraftProj",
        category="decision",
        source="ai_inferred",
        user=admin,
    )
    before = len(db.list_memories(admin, project="DraftProj", status="all"))
    rejected = intel.reject_draft(decision.draft_id, user=admin)
    assert rejected.status == "rejected"
    after = len(db.list_memories(admin, project="DraftProj", status="all"))
    assert after == before


def test_authority_hold_on_confirm(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    old = db.save(
        project="DraftProj",
        category="database",
        content="Reporting warehouse uses SQL Server 2016.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    fake = FakeLlmJudge(
        {
            "action": "SUPERSEDE",
            "reason": "year change",
            "existing_memory_id": old.id,
        }
    )
    intel = MemoryIntelligence(db, llm_judge=fake)
    decision = intel.propose(
        content="Reporting warehouse uses SQL Server 2022.",
        project="DraftProj",
        category="database",
        importance=5,
        source="ai_inferred",
        user=admin,
    )
    # propose applies authority hold → REVIEW
    assert decision.action == "REVIEW"
    draft = db.get_memory_draft(decision.draft_id, user=admin)
    assert draft is not None
    # Force SUPERSEDE on draft row to simulate bad LLM persist path
    with db.connect() as conn:
        conn.execute(
            "UPDATE memory_drafts SET action = 'SUPERSEDE', existing_memory_id = %s WHERE id = %s",
            (old.id, draft.id),
        )
        conn.commit()
    with pytest.raises(ValidationError):
        intel.confirm_draft(draft.id, user=admin)
    still = db.get(old.id)
    assert still is not None
    assert still.status == "active"


def test_secrets_not_sent_to_llm(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    fake = FakeLlmJudge({"action": "SAVE", "reason": "x", "existing_memory_id": None})
    intel = MemoryIntelligence(db, llm_judge=fake)
    with pytest.raises(ValidationError):
        intel.propose(
            content="Warehouse Password=SuperSecret123 for reporting.",
            project="DraftProj",
            category="infrastructure",
            source="ai_inferred",
            user=admin,
        )
    assert fake.calls == []


def test_rule_fallback_without_llm(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "false")
    intel = MemoryIntelligence(db, llm_judge=FakeLlmJudge())
    decision = intel.propose(
        content="Partner API rate limit is 120 requests per minute.",
        project="DraftProj",
        category="api",
        source="ai_inferred",
        user=admin,
        use_llm=False,
    )
    assert decision.draft_id is not None
    assert decision.action == "SAVE"


def test_mcp_draft_tools(db, admin_token, monkeypatch):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import (
        configure,
        memory_analyze,
        memory_draft_confirm,
        memory_draft_list,
    )

    monkeypatch.setenv("MEMORY_LLM_JUDGE", "true")
    configure(db)
    admin = db.get_user_by_token(admin_token)
    assert admin is not None
    # Inject fake judge via analyzing through MemoryIntelligence in tool — tools create new MI
    # So monkeypatch env and patch MemoryIntelligence in server path by setting Fake on module later.
    from central_brain.intelligence.llm_judge import FakeLlmJudge
    from central_brain.intelligence.memory import MemoryIntelligence

    original_init = MemoryIntelligence.__init__

    def _init(self, db, **kw):
        kw.setdefault("llm_judge", FakeLlmJudge({"action": "SAVE", "reason": "ok", "existing_memory_id": None}))
        original_init(self, db, **kw)

    monkeypatch.setattr(MemoryIntelligence, "__init__", _init)
    token = set_current_user(admin)
    try:
        raw = memory_analyze(
            content="Nightly jobs must not run during POS peak hours.",
            project="DraftProj",
            category="workflow",
            importance=4,
            source="ai_inferred",
        )
        decision = json.loads(raw)
        assert decision.get("draft_id") or (
            decision.get("decision") or {}
        ).get("draft_id")
        draft_id = decision.get("draft_id") or (decision.get("decision") or {}).get(
            "draft_id"
        )
        listed = json.loads(memory_draft_list(project="DraftProj"))
        assert any(d["id"] == draft_id for d in listed["drafts"])
        confirmed = json.loads(memory_draft_confirm(draft_id))
        assert confirmed.get("wrote") is True
    finally:
        reset_current_user(token)
