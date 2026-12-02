"""Phase 6 explicit memory feedback."""

from __future__ import annotations

from central_brain.intelligence.feedback import apply_memory_feedback


def test_feedback_useful(db, admin_user):
    mem = db.save(
        content="Embeddings are local via fastembed",
        project="FbProj",
        category="infrastructure",
        importance=4,
        source="developer_confirmed",
        user=admin_user,
    )
    result = apply_memory_feedback(
        db, memory_id=mem.id, feedback="useful", user=admin_user
    )
    assert result["content_mutated"] is False
    assert result["feedback"] == "useful"
    refreshed = db.get(mem.id)
    assert refreshed.useful_count >= 1


def test_feedback_not_useful_and_irrelevant(db, admin_user):
    mem = db.save(
        content="Temporary note about logging",
        project="FbProj2",
        category="convention",
        importance=2,
        source="ai_inferred",
        user=admin_user,
    )
    apply_memory_feedback(db, memory_id=mem.id, feedback="not_useful", user=admin_user)
    apply_memory_feedback(db, memory_id=mem.id, feedback="irrelevant", user=admin_user)
    refreshed = db.get(mem.id)
    assert refreshed.dismissed_count >= 2
    assert refreshed.content == mem.content


def test_feedback_incorrect_creates_draft_not_rewrite(db, admin_user):
    mem = db.save(
        content="Project uses Ollama for LLM",
        project="FbCorr",
        category="infrastructure",
        importance=5,
        source="developer_confirmed",
        user=admin_user,
    )
    result = apply_memory_feedback(
        db,
        memory_id=mem.id,
        feedback="incorrect",
        reason="Project migrated to MLX",
        correction_content="Project migrated to MLX for local LLM inference",
        user=admin_user,
    )
    assert result["content_mutated"] is False
    refreshed = db.get(mem.id)
    assert refreshed.content == "Project uses Ollama for LLM"
    assert refreshed.source == "developer_confirmed"
    assert result.get("draft") is not None
    assert result["draft"].get("draft_id")


def test_feedback_outdated_marks_stale_without_correction(db, admin_user):
    mem = db.save(
        content="Uses Docker Compose v1",
        project="FbStale",
        category="infrastructure",
        importance=3,
        source="conversation",
        user=admin_user,
    )
    result = apply_memory_feedback(
        db, memory_id=mem.id, feedback="outdated", user=admin_user
    )
    assert result["draft"] is None
    events = db.list_experience_events(
        "FbStale", event_type="memory_marked_stale", user=admin_user
    )
    assert len(events) >= 1
