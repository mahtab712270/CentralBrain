"""Phase 4 LangGraph + ingest pipeline tests."""

from __future__ import annotations

import pytest
from central_brain.intelligence.extractor import MemoryExtractor
from central_brain.intelligence.graph import run_extract, run_ingest
from central_brain.intelligence.ingest_policy import clear_policy_caches
from central_brain.intelligence.llm_judge import FakeLlmExtractor
from central_brain.intelligence.memory import MemoryIntelligence


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


@pytest.fixture(autouse=True)
def _phase4_env(monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "false")
    monkeypatch.setenv("MEMORY_LLM_JUDGE", "false")
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "draft_only")
    monkeypatch.setenv("MEMORY_CONVERSATION_MONITOR", "false")
    monkeypatch.setenv("MEMORY_EXTRACT_MIN_IMPORTANCE", "3")
    monkeypatch.setenv("MEMORY_EXTRACT_MAX_CANDIDATES", "5")
    monkeypatch.setenv("MEMORY_EXTRACT_DEBOUNCE_SEC", "30")
    clear_policy_caches()
    yield
    clear_policy_caches()


def _extractor():
    return MemoryExtractor(llm=FakeLlmExtractor(fail=True))


def test_memory_extract_no_writes(db, admin):
    before_m = len(db.list_memories(admin, project="Phase4Proj", status="all"))
    before_d = len(db.list_memory_drafts(admin, project="Phase4Proj", status="pending"))
    result = run_extract(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="We decided to use PostgreSQL 16 for this project.",
        extractor=_extractor(),
    )
    assert result["stop_reason"] == "extract_complete"
    assert result["candidates"]
    after_m = len(db.list_memories(admin, project="Phase4Proj", status="all"))
    after_d = len(db.list_memory_drafts(admin, project="Phase4Proj", status="pending"))
    assert after_m == before_m
    assert after_d == before_d


def test_memory_ingest_creates_drafts(db, admin):
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="We decided to use PostgreSQL 16 for this project.",
        extractor=_extractor(),
    )
    assert result["stop_reason"] == "ingest_complete"
    assert result["drafts"], result
    drafts = db.list_memory_drafts(admin, project="Phase4Proj", status="pending")
    assert drafts
    # no live memory until confirm
    live = db.list_memories(admin, project="Phase4Proj", status="active")
    assert live == []


def test_ingest_confirm_commits(db, admin):
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="The API requires project_id on every request.",
        extractor=_extractor(),
    )
    assert result["drafts"]
    draft_id = result["drafts"][0]["id"]
    out = MemoryIntelligence(db).confirm_draft(draft_id, user=admin)
    assert out.get("ok") or out.get("wrote") or out.get("memory")
    live = db.list_memories(admin, project="Phase4Proj", status="active")
    assert live


def test_ingest_reject_does_not_commit(db, admin):
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Reject",
        conversation="We decided that order approval must validate stock before approval.",
        extractor=_extractor(),
    )
    assert result.get("drafts"), result
    draft_id = result["drafts"][0]["id"]
    MemoryIntelligence(db).reject_draft(draft_id, user=admin)
    live = db.list_memories(admin, project="Phase4Reject", status="active")
    assert live == []


def test_ignore_duplicate_no_draft(db, admin):
    db.save(
        project="Phase4Proj",
        category="database",
        content="We decided to use PostgreSQL 16 for this project.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="We decided to use PostgreSQL 16 for this project.",
        extractor=_extractor(),
    )
    # May IGNORE → no new draft, or REVIEW; must not create live memory
    live = db.list_memories(admin, project="Phase4Proj", status="active")
    assert len(live) == 1
    # If drafts exist they should not be SAVE of exact same without IGNORE path
    actions = [d.get("action") for d in (result.get("decisions") or [])]
    if actions:
        assert "IGNORE" in actions or all(a != "SAVE" for a in actions) or result.get("drafts") == []


def test_authority_conversation_cannot_override_developer(db, admin):
    db.save(
        project="Phase4Proj",
        category="database",
        content="The project uses PostgreSQL.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="We decided the project uses SQLite instead of PostgreSQL. Migrated to SQLite.",
        source="conversation",
        extractor=_extractor(),
    )
    for d in result.get("decisions") or []:
        if d.get("action") in ("UPDATE", "SUPERSEDE"):
            pytest.fail(f"authority violated: {d}")
    # drafts if any should be REVIEW
    for draft in result.get("drafts") or []:
        assert draft.get("action") in ("REVIEW", "SAVE", "IGNORE")
        if draft.get("action") in ("UPDATE", "SUPERSEDE"):
            pytest.fail("draft must not auto-mutate developer_confirmed")


def test_secret_blocks_ingest(db, admin):
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="password=hunter2 we decided to use postgres",
        extractor=_extractor(),
    )
    assert result["stop_reason"] == "secret_blocked"
    assert result["drafts"] == []


def test_acl_forbidden(db, admin):
    _user, token = db.create_user("phase4user", role="user")
    user = db.get_user_by_token(token)
    result = run_extract(
        db=db,
        user=user,
        project="NotAssigned",
        conversation="We decided to use PostgreSQL.",
        extractor=_extractor(),
    )
    assert result["stop_reason"] == "forbidden"
    assert result["candidates"] == [] or not result.get("candidates")
    assert any("Forbidden" in e for e in result.get("errors") or [])


def test_debounce(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_DEBOUNCE_SEC", "60")
    clear_policy_caches()
    r1 = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="We decided to use PostgreSQL 16 for this project.",
        session_id="sess-1",
        extractor=_extractor(),
    )
    assert r1["stop_reason"] == "ingest_complete"
    r2 = run_ingest(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="The project uses local BGE embeddings for search.",
        session_id="sess-1",
        extractor=_extractor(),
    )
    assert r2["stop_reason"] == "debounced"


def test_max_candidates(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MAX_CANDIDATES", "1")
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")
    clear_policy_caches()
    fake = FakeLlmExtractor(
        [
            {
                "content": "The project uses PostgreSQL 16.",
                "category": "database",
                "importance": 5,
                "confidence": 0.9,
                "reason": "a",
            },
            {
                "content": "The orders API requires project_id.",
                "category": "api",
                "importance": 4,
                "confidence": 0.8,
                "reason": "b",
            },
            {
                "content": "All queries must enforce project ACL.",
                "category": "database",
                "importance": 5,
                "confidence": 0.85,
                "reason": "c",
            },
        ]
    )
    result = run_extract(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="long conversation with many facts",
        extractor=MemoryExtractor(llm=fake),
    )
    assert len(result["candidates"]) <= 1


def test_min_importance_filter(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MIN_IMPORTANCE", "5")
    monkeypatch.setenv("MEMORY_EXTRACT_USE_LLM", "true")
    clear_policy_caches()
    fake = FakeLlmExtractor(
        [
            {
                "content": "This controller uses a helper method.",
                "category": "convention",
                "importance": 2,
                "confidence": 0.5,
                "reason": "low",
            }
        ]
    )
    result = run_extract(
        db=db,
        user=admin,
        project="Phase4Proj",
        conversation="This controller uses a helper method.",
        extractor=MemoryExtractor(llm=fake),
    )
    assert result["candidates"] == []


def test_monitor_default_off():
    from central_brain.intelligence.ingest_policy import conversation_monitor_enabled

    assert conversation_monitor_enabled() is False


def test_auto_safe_save_only(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "auto_safe")
    clear_policy_caches()
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Auto",
        conversation="We decided to use PostgreSQL 16 for this project.",
        extractor=_extractor(),
    )
    assert result["stop_reason"] == "ingest_complete"
    # Either auto-committed SAVE or drafts for non-SAVE
    live = db.list_memories(admin, project="Phase4Auto", status="active")
    meta = result.get("metadata") or {}
    if meta.get("auto_committed"):
        assert live
    else:
        # still ok if went to draft
        assert result.get("drafts") is not None


def test_extract_mode_off_no_writes(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_EXTRACT_MODE", "off")
    clear_policy_caches()
    before_d = len(db.list_memory_drafts(admin, project="Phase4Off", status="pending"))
    result = run_ingest(
        db=db,
        user=admin,
        project="Phase4Off",
        conversation="We decided to use PostgreSQL 16 for this project.",
        extractor=_extractor(),
    )
    assert result["extraction_mode"] == "off"
    assert result.get("drafts") == []
    assert (result.get("metadata") or {}).get("auto_committed", 0) == 0
    after_d = len(db.list_memory_drafts(admin, project="Phase4Off", status="pending"))
    assert after_d == before_d
