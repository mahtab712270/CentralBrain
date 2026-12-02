"""Phase 3 memory intelligence (analyze / commit) tests."""

from __future__ import annotations

import json

import pytest
from central_brain.intelligence.memory import MemoryIntelligence, cosine_similarity
from central_brain.models import ForbiddenError, ValidationError, contains_secrets


@pytest.fixture()
def admin(db, admin_token):
    user = db.get_user_by_token(admin_token)
    assert user is not None
    return user


@pytest.fixture()
def intel(db):
    return MemoryIntelligence(db)


def test_cosine_identical():
    v = [0.1, 0.2, 0.3]
    assert cosine_similarity(v, v) == pytest.approx(1.0)


def test_durable_save(intel, admin, db):
    before = len(db.list_memories(admin, project="Phase3Proj", status="active"))
    decision = intel.analyze(
        content="Stock adjustments must post to ledger within 5 minutes.",
        project="Phase3Proj",
        category="business_rule",
        importance=4,
        source="ai_inferred",
        user=admin,
    )
    assert decision.action == "SAVE"
    assert decision.is_durable is True
    after = len(db.list_memories(admin, project="Phase3Proj", status="active"))
    assert after == before  # analyze does not write


def test_debug_ignore(intel, admin):
    decision = intel.analyze(
        content="Temporary debug: print(order_id) while fixing stock sync.",
        project="Phase3Proj",
        category="bug",
        source="ai_inferred",
        user=admin,
    )
    assert decision.action == "IGNORE"
    assert decision.is_durable is False


def test_duplicate_ignore(intel, admin, db):
    content = "Entity Framework 6 is used for the Acme data layer."
    db.save(
        project="Phase3Proj",
        category="architecture",
        content=content,
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    decision = intel.analyze(
        content=content,
        project="Phase3Proj",
        category="architecture",
        source="ai_inferred",
        user=admin,
    )
    assert decision.action == "IGNORE"
    assert decision.is_duplicate is True


def test_conflict_supersede_and_history(intel, admin, db):
    old = db.save(
        project="Phase3Proj",
        category="database",
        content="Production OLTP uses SQL Server 2016.",
        importance=5,
        source="conversation",
        user=admin,
    )
    decision = intel.analyze(
        content="Production OLTP uses SQL Server 2022.",
        project="Phase3Proj",
        category="database",
        importance=5,
        source="project_file",
        user=admin,
    )
    assert decision.action == "SUPERSEDE"
    assert decision.is_conflicting is True
    assert decision.existing_memory_id == old.id

    result = intel.commit(
        content="Production OLTP uses SQL Server 2022.",
        project="Phase3Proj",
        category="database",
        action="SUPERSEDE",
        importance=5,
        source="project_file",
        existing_memory_id=old.id,
        user=admin,
    )
    assert result["wrote"] is True
    old_row = db.get(old.id)
    assert old_row is not None
    assert old_row.status == "superseded"
    new_id = result["memory"]["new"]["id"]
    new_row = db.get(new_id)
    assert new_row is not None
    assert new_row.status == "active"
    assert "2022" in new_row.content


def test_ai_cannot_supersede_developer_confirmed(intel, admin, db):
    old = db.save(
        project="Phase3Proj",
        category="database",
        content="Warehouse DB is SQL Server 2016 for reporting.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    decision = intel.analyze(
        content="Warehouse DB is SQL Server 2022 for reporting.",
        project="Phase3Proj",
        category="database",
        importance=5,
        source="ai_inferred",
        user=admin,
    )
    assert decision.action == "REVIEW"
    assert decision.is_conflicting is True
    assert decision.existing_memory_id == old.id

    with pytest.raises(ValidationError):
        intel.commit(
            content="Warehouse DB is SQL Server 2022 for reporting.",
            project="Phase3Proj",
            category="database",
            action="SUPERSEDE",
            source="ai_inferred",
            existing_memory_id=old.id,
            user=admin,
        )


def test_analyze_does_not_write(intel, admin, db):
    count_before = len(db.list_memories(admin, project="Phase3Proj", status="all"))
    intel.analyze(
        content="API rate limit is 120 requests per minute for partner keys.",
        project="Phase3Proj",
        category="api",
        source="ai_inferred",
        user=admin,
    )
    count_after = len(db.list_memories(admin, project="Phase3Proj", status="all"))
    assert count_after == count_before


def test_commit_save_executes(intel, admin, db):
    result = intel.commit(
        content="Nightly jobs must not run during POS peak hours.",
        project="Phase3Proj",
        category="workflow",
        action="SAVE",
        importance=4,
        source="ai_inferred",
        user=admin,
    )
    assert result["wrote"] is True
    assert result["memory"]["id"] > 0
    # audit row
    with db.connect() as conn:
        row = conn.execute(
            "SELECT action FROM memory_decisions WHERE resulting_memory_id = %s",
            (result["memory"]["id"],),
        ).fetchone()
    assert row["action"] == "SAVE"


def test_secrets_rejected(intel, admin):
    with pytest.raises(ValidationError):
        intel.analyze(
            content="Connection string Password=SuperSecret123 for warehouse.",
            project="Phase3Proj",
            category="infrastructure",
            source="ai_inferred",
            user=admin,
        )

    with pytest.raises(ValidationError):
        intel.commit(
            content="api_key=abcd1234secretvaluehere",
            project="Phase3Proj",
            category="infrastructure",
            action="SAVE",
            user=admin,
        )


def test_acl_forbidden(db, admin_token):
    _user, token = db.create_user("phase3user", role="user")
    user = db.get_user_by_token(token)
    assert user is not None
    db.ensure_project("OtherOnly")
    db.assign_project(user.id, "OtherOnly")
    intel = MemoryIntelligence(db)
    with pytest.raises(ForbiddenError):
        intel.analyze(
            content="Should not see other projects.",
            project="Phase3Proj",
            category="decision",
            user=user,
        )


def test_context_ranks_authority_and_demotes_low_importance(db, admin):
    db.save(
        project="CtxRank",
        category="preference",
        content="Low importance note about editor font.",
        importance=1,
        source="ai_inferred",
        user=admin,
    )
    db.save(
        project="CtxRank",
        category="architecture",
        content="Confirmed: hexagonal layout for domain services.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    db.save(
        project="CtxRank",
        category="architecture",
        content="Maybe use CQRS later.",
        importance=3,
        source="ai_inferred",
        user=admin,
    )
    ctx = db.context("CtxRank", user=admin)
    assert ctx[0].source == "developer_confirmed"
    assert "hexagonal" in ctx[0].content


def test_mcp_analyze_commit_tools(db, admin_token, monkeypatch):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import configure, memory_analyze, memory_commit

    configure(db)
    admin = db.get_user_by_token(admin_token)
    assert admin is not None
    token = set_current_user(admin)
    try:
        raw = memory_analyze(
            content="Partner invoices settle T+2 business days.",
            project="Phase3Proj",
            category="business_rule",
            importance=4,
            source="ai_inferred",
        )
        decision = json.loads(raw)
        assert decision.get("action") == "SAVE" or (
            decision.get("decision") or {}
        ).get("action") == "SAVE"
        assert "error" not in decision
        # draft_only default → draft_id present; auto_safe SAVE → memory
        assert decision.get("draft_id") or decision.get("auto_committed") or decision.get(
            "memory"
        )

        raw2 = memory_commit(
            content="Partner invoices settle T+2 business days.",
            project="Phase3Proj",
            category="business_rule",
            action="SAVE",
            importance=4,
            source="ai_inferred",
        )
        result = json.loads(raw2)
        assert result.get("wrote") is True
    finally:
        reset_current_user(token)


def test_contains_secrets_helper():
    assert contains_secrets("password=abc")
    assert not contains_secrets("Use strong passwords for operators.")
