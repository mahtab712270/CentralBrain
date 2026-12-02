"""2.0 Phase 1: contradiction engine (detect, drafts, retrieval resolution, manual resolve)."""

from __future__ import annotations

import json

import pytest
from central_brain.intelligence.conflicts import (
    KIND_CONTRADICTS,
    KIND_SCOPE,
    KIND_SUPERSEDE,
    after_write,
    classify_pair,
    list_conflicts,
    resolve_conflict,
    resolve_for_retrieval,
)
from central_brain.models import ValidationError


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def test_classify_scope_split_before_temporal():
    verdict = classify_pair("Use repository pattern", "Repository layer removed from new services")
    assert verdict is not None and verdict["kind"] == KIND_SCOPE


def test_classify_supersede_candidate():
    verdict = classify_pair(
        "Background jobs run on Hangfire.",
        "Background jobs migrated to Quartz; Hangfire removed.",
    )
    assert verdict is not None and verdict["kind"] == KIND_SUPERSEDE


def test_classify_negation_and_version():
    neg = classify_pair("Controllers call the database directly.", "Controllers never call the database directly.")
    assert neg is not None and neg["kind"] == KIND_CONTRADICTS
    ver = classify_pair("Backend targets .NET 6.0 runtime.", "Backend targets .NET 8.0 runtime.")
    assert ver is not None and ver["kind"] == KIND_CONTRADICTS


def test_classify_compatible_is_none():
    assert classify_pair("Orders API uses PostgreSQL.", "Orders API logs to Seq.") is None
    assert classify_pair("Payments use Stripe.", "Customer emails go through SendGrid.") is None


def _save(db, admin, content, *, project="Conflicts", source="project_file", **kw):
    return db.save(project=project, category="architecture", content=content, source=source, user=admin, **kw)


def test_detect_creates_link_and_supersede_draft(db, admin):
    old = _save(db, admin, "Background jobs run on Hangfire.")
    new = _save(db, admin, "Background jobs migrated to Quartz; Hangfire removed.")
    found = after_write(db, new)
    assert len(found) == 1
    entry = found[0]
    assert entry["kind"] == KIND_SUPERSEDE
    assert entry["newer_id"] == new.id and entry["older_id"] == old.id
    assert entry["draft_id"]
    link = db.get_memory_link(entry["link_id"])
    assert link.relationship == "contradicts" and link.source == "system" and link.status == "active"
    # Nothing auto-superseded.
    assert db.get(old.id).status == "active"
    # Idempotent: no duplicate link or draft.
    assert after_write(db, new) == []
    assert len(db.pending_conflict_drafts(old.id, new.id)) == 1


def test_confirm_conflict_draft_marks_superseded_without_duplicate(db, admin):
    from central_brain.intelligence.memory import MemoryIntelligence

    old = _save(db, admin, "Background jobs run on Hangfire.")
    new = _save(db, admin, "Background jobs migrated to Quartz; Hangfire removed.")
    entry = after_write(db, new)[0]
    before = db.count_memories(admin, project="Conflicts", status="all")
    result = MemoryIntelligence(db).confirm_draft(entry["draft_id"], user=admin)
    assert result["action"] == "SUPERSEDE"
    assert db.count_memories(admin, project="Conflicts", status="all") == before
    old_now = db.get(old.id)
    assert old_now.status == "superseded" and old_now.superseded_by == new.id
    assert old_now.valid_until
    assert db.get_memory_link(entry["link_id"]).status == "resolved"


def test_retrieval_demotes_loser(db, admin):
    loser = _save(db, admin, "Controllers call the database directly.", source="ai_inferred", project="Resolve")
    winner = _save(
        db, admin, "Controllers never call the database directly.", source="developer_confirmed", project="Resolve"
    )
    found = after_write(db, winner)
    assert found and found[0]["kind"] == KIND_CONTRADICTS
    ordered = resolve_for_retrieval(db, [db.get(loser.id), db.get(winner.id)])
    assert [m.id for m in ordered] == [winner.id, loser.id]
    assert ordered[1].conflict_note and f"#{winner.id}" in ordered[1].conflict_note
    hits = db.search("controllers call the database directly", project="Resolve", user=admin)
    ids = [m.id for m in hits]
    assert ids.index(winner.id) < ids.index(loser.id)
    assert any(m.to_dict().get("conflict_note") for m in hits)


def test_scope_split_keeps_both(db, admin):
    a = _save(db, admin, "Use repository pattern for data access.", project="Scopes")
    b = _save(db, admin, "Repository layer removed from new services data access.", project="Scopes")
    found = after_write(db, b)
    assert found and found[0]["kind"] == KIND_SCOPE
    assert "draft_id" not in found[0]
    ordered = resolve_for_retrieval(db, [db.get(a.id), db.get(b.id)])
    assert {m.id for m in ordered} == {a.id, b.id}
    assert all("Scope-split" in (m.conflict_note or "") for m in ordered)


def test_resolve_supersede_scope_split_dismiss(db, admin):
    old = _save(db, admin, "Background jobs run on Hangfire.", project="Manual")
    new = _save(db, admin, "Background jobs migrated to Quartz; Hangfire removed.", project="Manual")
    link_id = after_write(db, new)[0]["link_id"]
    listed = list_conflicts(db, "Manual", user=admin)
    assert listed[0]["link"]["id"] == link_id and listed[0]["pending_draft_ids"]
    res = resolve_conflict(db, link_id, resolution="supersede", user=admin, reason="confirmed by lead")
    assert res["link"]["status"] == "resolved" and res["link"]["resolution"] == "supersede"
    assert db.get(old.id).status == "superseded"
    assert db.pending_conflict_drafts(old.id, new.id) == []
    with pytest.raises(ValidationError):
        resolve_conflict(db, link_id, resolution="dismiss", user=admin)

    a = _save(db, admin, "Controllers call the database directly.", project="Manual2")
    b = _save(db, admin, "Controllers never call the database directly.", project="Manual2")
    lid = after_write(db, b)[0]["link_id"]
    with pytest.raises(ValidationError):
        resolve_conflict(db, lid, resolution="scope_split", user=admin)
    res = resolve_conflict(
        db, lid, resolution="scope_split", scope_newer="new services", scope_older="legacy MVC", user=admin
    )
    assert db.get(a.id).scope == "legacy MVC" and db.get(b.id).scope == "new services"
    assert db.list_memory_versions(a.id)[0].change_kind == "conflict_resolve"

    c = _save(db, admin, "Backend targets .NET 6.0 runtime.", project="Manual3")
    d = _save(db, admin, "Backend targets .NET 8.0 runtime.", project="Manual3")
    lid3 = after_write(db, d)[0]["link_id"]
    res = resolve_conflict(db, lid3, resolution="dismiss", user=admin)
    assert res["link"]["status"] == "dismissed"
    assert list_conflicts(db, "Manual3", user=admin) == []
    assert len(list_conflicts(db, "Manual3", status="all", user=admin)) == 1
    assert db.get(c.id).status == "active"


def test_detection_disabled(db, admin, monkeypatch):
    monkeypatch.setenv("MEMORY_CONFLICT_DETECT", "false")
    _save(db, admin, "Background jobs run on Hangfire.", project="Off")
    new = _save(db, admin, "Background jobs migrated to Quartz; Hangfire removed.", project="Off")
    assert after_write(db, new) == []


def test_mcp_save_reports_conflicts_and_tools(db, admin):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import (
        configure,
        memory_conflict_resolve,
        memory_conflicts,
        memory_save,
    )

    configure(db)
    token = set_current_user(admin)
    try:
        json.loads(
            memory_save(project="McpConf", category="api", content="Public API is versioned as v1.0 in the URL path.")
        )
        second = json.loads(
            memory_save(project="McpConf", category="api", content="Public API is versioned as v2.0 in the URL path.")
        )
        assert second.get("conflicts")
        listed = json.loads(memory_conflicts("McpConf"))
        assert len(listed["conflicts"]) == 1
        lid = listed["conflicts"][0]["link"]["id"]
        res = json.loads(memory_conflict_resolve(lid, "supersede"))
        assert res["link"]["status"] == "resolved"
        assert json.loads(memory_conflicts("McpConf"))["conflicts"] == []
    finally:
        reset_current_user(token)
