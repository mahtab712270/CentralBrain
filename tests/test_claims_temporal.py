"""2.0 Phase 1: claim fields, versions, temporal supersede, as_of, verify, history."""

from __future__ import annotations

import json

import pytest
from central_brain.models import ValidationError


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def test_save_claim_fields_and_version(db, admin):
    mem = db.save(
        project="Claims",
        category="architecture",
        content="Orders API uses the repository pattern.",
        importance=4,
        source="ai_inferred",
        user=admin,
        scope="legacy MVC services",
        evidence=[{"kind": "approved_doc", "ref": "docs/architecture.md", "excerpt": "Repository layer"}],
        stability="stable",
    )
    assert mem.scope == "legacy MVC services"
    assert mem.evidence[0]["kind"] == "approved_doc"
    assert mem.evidence[0]["added_at"]
    assert mem.stability == "stable"
    assert mem.verification_status == "unverified"
    assert mem.valid_from and mem.valid_until is None
    assert mem.author_user_id == admin.id
    versions = db.list_memory_versions(mem.id)
    assert [v.change_kind for v in versions] == ["create"]
    assert versions[0].snapshot["content"] == mem.content
    assert "embedding" not in versions[0].snapshot


def test_developer_confirmed_is_verified(db, admin):
    mem = db.save(
        project="Claims",
        category="decision",
        content="Payments go through Stripe.",
        source="developer_confirmed",
        user=admin,
    )
    assert mem.verification_status == "verified"
    assert mem.last_verified_at


def test_invalid_claim_fields_rejected(db, admin):
    with pytest.raises(ValidationError):
        db.save(project="Claims", category="decision", content="X uses Y.", stability="forever", user=admin)
    with pytest.raises(ValidationError):
        db.save(
            project="Claims",
            category="decision",
            content="X uses Y.",
            evidence=[{"kind": "rumor", "ref": "hallway"}],
            user=admin,
        )
    with pytest.raises(ValidationError):
        db.save(
            project="Claims",
            category="decision",
            content="X uses Y.",
            evidence=[{"kind": "repo_config", "excerpt": "password=hunter2"}],
            user=admin,
        )
    with pytest.raises(ValidationError):
        db.save(project="Claims", category="decision", content="X uses Y.", valid_from="not-a-date", user=admin)


def test_update_writes_versions(db, admin):
    mem = db.save(project="Claims", category="convention", content="Tabs for indentation.", user=admin)
    db.update(mem.id, importance=5, user=admin, reason="team agreed")
    db.update(mem.id, status="archived", user=admin)
    kinds = [v.change_kind for v in db.list_memory_versions(mem.id)]
    assert kinds == ["status", "update", "create"]
    reasons = [v.reason for v in db.list_memory_versions(mem.id)]
    assert "team agreed" in reasons


def test_supersede_sets_validity_and_as_of(db, admin):
    old = db.save(
        project="Temporal",
        category="database",
        content="Customer data lives in SQL Server 2016.",
        importance=4,
        source="project_file",
        user=admin,
        valid_from="2024-01-01T00:00:00Z",
    )
    result = db.supersede(
        old.id,
        "Customer data lives in PostgreSQL 16.",
        user=admin,
        reason="migration completed",
        evidence=[{"kind": "code_change", "ref": "db/migrations/0042.sql"}],
        effective_at="2026-03-01T00:00:00Z",
    )
    new_id = result["new"]["id"]
    assert result["old"]["valid_until"] == "2026-03-01T00:00:00Z"
    assert result["new"]["valid_from"] == "2026-03-01T00:00:00Z"
    assert result["new"]["evidence"][0]["kind"] == "code_change"

    current = db.search("customer data lives", project="Temporal", user=admin, mode="hybrid")
    ids = [m.id for m in current]
    assert new_id in ids and old.id not in ids

    past = db.search(
        "customer data lives", project="Temporal", user=admin, mode="hybrid", as_of="2025-06-01"
    )
    past_ids = [m.id for m in past]
    assert old.id in past_ids and new_id not in past_ids

    ctx_ids = [m.id for m in db.context("Temporal", user=admin)]
    assert new_id in ctx_ids and old.id not in ctx_ids

    old_versions = db.list_memory_versions(old.id)
    assert old_versions[0].change_kind == "superseded"
    assert old_versions[0].reason == "migration completed"
    assert db.list_memory_versions(new_id)[0].change_kind == "supersede"


def test_expired_claim_hidden(db, admin):
    mem = db.save(
        project="Temporal",
        category="workflow",
        content="Code freeze applies to the release branch.",
        user=admin,
        valid_from="2020-01-01T00:00:00Z",
        valid_until="2020-02-01T00:00:00Z",
    )
    hits = db.search("code freeze release branch", project="Temporal", user=admin)
    assert mem.id not in [m.id for m in hits]
    assert mem.id not in [m.id for m in db.context("Temporal", user=admin)]
    past = db.search("code freeze release branch", project="Temporal", user=admin, as_of="2020-01-15")
    assert mem.id in [m.id for m in past]


def test_history_chain(db, admin):
    a = db.save(project="Hist", category="api", content="Auth uses session cookies.", user=admin)
    b = db.supersede(a.id, "Auth uses signed JWTs.", user=admin)["new"]["id"]
    c = db.supersede(b, "Auth uses OAuth2 with PKCE.", user=admin)["new"]["id"]
    hist = db.history(b, user=admin)
    assert [x["id"] for x in hist["chain"]] == [a.id, b, c]
    assert hist["current_id"] == c
    assert {v["change_kind"] for v in hist["versions"]} >= {"supersede", "superseded"}


def test_verify_appends_evidence(db, admin):
    mem = db.save(project="Verify", category="decision", content="Queue is RabbitMQ.", user=admin)
    v = db.verify(
        mem.id,
        status="verified",
        evidence={"kind": "repo_config", "ref": "docker-compose.yml", "excerpt": "rabbitmq:3"},
        user=admin,
    )
    assert v.verification_status == "verified"
    assert v.last_verified_at
    assert v.evidence[-1]["ref"] == "docker-compose.yml"
    d = db.verify(mem.id, status="disputed", reason="saw Kafka in prod", user=admin)
    assert d.verification_status == "disputed"
    assert len(d.evidence) == 1
    assert db.list_memory_versions(mem.id)[0].change_kind == "verify"


def test_backfill_idempotent(db, admin):
    mem = db.save(project="Backfill", category="decision", content="Uses Redis cache.", user=admin)
    with db.connect() as conn:
        conn.execute("UPDATE memories SET valid_from = NULL WHERE id = %s", (mem.id,))
        changed = db.backfill_claims(conn, "Backfill")
        again = db.backfill_claims(conn, "Backfill")
        conn.commit()
    assert changed >= 1 and again == 0
    assert db.get(mem.id).valid_from == mem.created_at


def test_mcp_temporal_tools(db, admin):
    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import (
        configure,
        memory_history,
        memory_save,
        memory_search,
        memory_supersede,
        memory_verify,
    )

    configure(db)
    token = set_current_user(admin)
    try:
        saved = json.loads(
            memory_save(
                project="McpTemporal",
                category="infrastructure",
                content="Deploys run on Azure App Service.",
                scope="production",
                evidence=[{"kind": "human_decision", "ref": "ADR-7"}],
                stability="stable",
            )
        )
        assert saved["scope"] == "production"
        sup = json.loads(
            memory_supersede(
                saved["id"], "Deploys run on Docker behind Cloudflare Tunnel.", reason="moved off Azure"
            )
        )
        new_id = sup["new"]["id"]
        assert sup["new"]["scope"] == "production"
        hist = json.loads(memory_history(new_id))
        assert [x["id"] for x in hist["chain"]] == [saved["id"], new_id]
        ver = json.loads(memory_verify(new_id, status="verified"))
        assert ver["verification_status"] == "verified"
        found = json.loads(memory_search("deploys run", project="McpTemporal"))
        assert found["memories"][0]["id"] == new_id
        assert found["memories"][0]["why"]["ranker"] in ("rrf", "legacy", "keyword")
        past = json.loads(memory_search("deploys run", project="McpTemporal", as_of="2000-01-01"))
        assert past["memories"] == []
    finally:
        reset_current_user(token)
