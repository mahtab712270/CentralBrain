"""Phase 6 experience events."""

from __future__ import annotations

import pytest
from central_brain.intelligence.experience import record_experience, sanitize_experience_metadata
from central_brain.models import ValidationError


def test_record_experience_event(db, admin_user):
    mem = db.save(
        content="Uses PostgreSQL for persistence",
        project="LearnProj",
        category="architecture",
        importance=4,
        source="developer_confirmed",
        user=admin_user,
    )
    ev = record_experience(
        db,
        project="LearnProj",
        event_type="memory_retrieved",
        source="implicit",
        memory_id=mem.id,
        metadata={"usage_event": "retrieved"},
        user=admin_user,
    )
    assert ev.id > 0
    assert ev.project == "LearnProj"
    assert ev.memory_id == mem.id
    listed = db.list_experience_events("LearnProj", user=admin_user)
    assert any(e.id == ev.id for e in listed)


def test_experience_project_isolation(db, admin_user):
    a = db.save(
        content="Project A uses Postgres",
        project="ExpA",
        category="database",
        importance=3,
        source="developer_confirmed",
        user=admin_user,
    )
    db.save(
        content="Project B uses SQL Server",
        project="ExpB",
        category="database",
        importance=3,
        source="developer_confirmed",
        user=admin_user,
    )
    record_experience(
        db,
        project="ExpA",
        event_type="feedback_useful",
        source="explicit",
        memory_id=a.id,
        user=admin_user,
    )
    assert db.count_experience_events("ExpA", user=admin_user) >= 1
    assert db.count_experience_events("ExpB", user=admin_user) == 0


def test_experience_rejects_secrets_in_metadata(db, admin_user):
    with pytest.raises(ValidationError):
        sanitize_experience_metadata({"note": "api_key=sk-secret-value-here"})


def test_experience_rejects_conversation_blob():
    with pytest.raises(ValidationError):
        sanitize_experience_metadata(
            {
                "note": "line1\n" + ("x" * 130),
            }
        )


def test_usage_emits_experience(db, admin_user):
    mem = db.save(
        content="Hybrid search uses pgvector",
        project="UsageExp",
        category="architecture",
        importance=4,
        source="developer_confirmed",
        user=admin_user,
    )
    db.record_memory_usage([mem.id], event="retrieved", user=admin_user)
    events = db.list_experience_events(
        "UsageExp", event_type="memory_retrieved", user=admin_user
    )
    assert len(events) >= 1
    assert events[0].memory_id == mem.id
