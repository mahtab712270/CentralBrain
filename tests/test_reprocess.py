"""2.0 Phase 1: reprocess existing data (runner, API, MCP, ACL)."""

from __future__ import annotations

import json
import time

import pytest
from central_brain.intelligence import reprocess
from central_brain.models import ForbiddenError
from starlette.testclient import TestClient


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def _make_legacy(db, memory_id: int, *, stability: str = "moderate") -> None:
    """Simulate a pre-2.0 row: no validity, default stability, no version history."""
    with db.connect() as conn:
        conn.execute(
            "UPDATE memories SET valid_from = NULL, stability = %s WHERE id = %s",
            (stability, memory_id),
        )
        conn.execute("DELETE FROM memory_versions WHERE memory_id = %s", (memory_id,))
        conn.commit()


def _versions(db, memory_id: int, kind: str) -> int:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM memory_versions WHERE memory_id = %s AND change_kind = %s",
            (memory_id, kind),
        ).fetchone()
    return int(row["c"])


def _run(db, project, steps, **kw):
    return reprocess.submit(db, project, steps, background=False, **kw)


class FakeEnricher:
    def __init__(self, out):
        self.out = out
        self.calls = []

    def enrich(self, memory):
        self.calls.append(memory.id)
        return dict(self.out)


def test_backfill_idempotent(db, admin):
    m = db.save(project="Rp", category="architecture", content="Services talk over gRPC.", user=admin)
    _make_legacy(db, m.id)
    job = _run(db, "Rp", ["backfill"])
    assert job["status"] == "done" and job["changed"] == 1
    fresh = db.get(m.id)
    assert fresh.valid_from == fresh.created_at
    assert fresh.stability == "stable"
    assert _versions(db, m.id, "reprocess_backfill") == 1

    again = _run(db, "Rp", ["backfill"])
    assert again["status"] == "done" and again["changed"] == 0
    assert _versions(db, m.id, "reprocess_backfill") == 1


def test_dry_run_writes_nothing(db, admin):
    m = db.save(project="Rp", category="bug", content="Login flickers on Safari 17.", user=admin)
    _make_legacy(db, m.id)
    job = _run(db, "Rp", ["backfill", "quality"], dry_run=True)
    assert job["status"] == "done" and job["dry_run"]
    assert job["summary"]["backfill"]["changed"] == 1
    fresh = db.get(m.id)
    assert fresh.valid_from is None and fresh.stability == "moderate"
    assert _versions(db, m.id, "reprocess_backfill") == 0
    assert db.get_learning_profile(m.id) is None


def test_llm_enrich_fills_empty_and_never_adds_evidence_to_developer_confirmed(db, admin):
    ai = db.save(project="Rp", category="api", content="Webhooks retry 3 times.", source="ai_inferred", user=admin)
    dev = db.save(
        project="Rp", category="api", content="Webhooks are signed.", source="developer_confirmed", user=admin
    )
    scoped = db.save(
        project="Rp", category="api", content="Legacy API uses XML.", source="conversation",
        scope="legacy MVC app", user=admin,
    )
    fake = FakeEnricher(
        {"scope": "new services", "stability": "volatile", "evidence_kind": "code_change", "confidence": 0.9}
    )
    job = _run(db, "Rp", ["llm_enrich"], enricher=fake)
    assert job["status"] == "done"
    got = db.get(ai.id)
    assert got.scope == "new services" and got.stability == "volatile"
    assert got.evidence and got.evidence[0]["kind"] == "code_change"
    assert _versions(db, ai.id, "reprocess_enrich") == 1
    assert db.get(scoped.id).scope == "legacy MVC app"
    dev_got = db.get(dev.id)
    assert dev_got.scope == "new services" and dev_got.stability == "volatile"
    assert dev_got.evidence == [] and dev_got.source == "developer_confirmed"
    assert dev_got.verification_status == "verified"
    assert _versions(db, dev.id, "reprocess_enrich") == 1

    fake.calls.clear()
    _run(db, "Rp", ["llm_enrich"], enricher=fake)
    assert dev.id not in fake.calls, "developer_confirmed with scope + stability has nothing left to fill"


def test_llm_enrich_low_confidence_and_authority_cap(db, admin):
    m = db.save(project="Rp", category="api", content="Rate limit is 100 rpm.", source="conversation", user=admin)
    job = _run(db, "Rp", ["llm_enrich"], enricher=FakeEnricher({"scope": "x", "confidence": 0.2}))
    assert job["skipped"] == 1 and db.get(m.id).scope == ""
    _run(
        db, "Rp", ["llm_enrich"],
        enricher=FakeEnricher({"evidence_kind": "human_decision", "confidence": 0.95}),
    )
    assert db.get(m.id).evidence == []


def test_llm_enrich_skip_rules_and_pending_only(db, admin):
    full = db.save(
        project="RpK", category="api", content="Legacy API uses XML.", source="conversation",
        scope="legacy MVC app", stability="stable",
        evidence=[{"kind": "code_change", "ref": "api/xml.cs"}], user=admin,
    )
    open_ = db.save(project="RpK", category="api", content="Retries use jitter.", source="conversation", user=admin)
    fake = FakeEnricher({"scope": "", "confidence": 0.9})
    first = _run(db, "RpK", ["llm_enrich"], enricher=fake)
    assert fake.calls == [open_.id], "rows with nothing left to fill never reach the LLM"
    assert first["summary"]["llm_enrich"]["changed"] == 0
    assert not db.claims_pending(full.id) and not db.claims_pending(open_.id)

    pending_only = _run(db, "RpK", ["llm_enrich"], enricher=fake, pending_only=True)
    assert pending_only["pending_only"] and fake.calls == [open_.id]
    _run(db, "RpK", ["llm_enrich"], enricher=fake)
    assert fake.calls == [open_.id, open_.id], "manual jobs still force a re-check"

    db.update(open_.id, content="Retries use full jitter and a 30s cap.", user=admin)
    assert db.claims_pending(open_.id)
    _run(db, "RpK", ["llm_enrich"], enricher=fake, pending_only=True)
    assert fake.calls[-1] == open_.id and len(fake.calls) == 3


def test_llm_enrich_dry_run_does_not_mark_checked(db, admin):
    m = db.save(project="RpDr", category="api", content="Cache TTL is 5 minutes.", source="conversation", user=admin)
    _run(db, "RpDr", ["llm_enrich"], enricher=FakeEnricher({"scope": "api", "confidence": 0.9}), dry_run=True)
    assert db.claims_pending(m.id) and db.get(m.id).scope == ""


def test_llm_enrich_skipped_when_not_configured(db, admin, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    db.save(project="Rp", category="api", content="Health endpoint is /healthz.", source="conversation", user=admin)
    job = _run(db, "Rp", ["llm_enrich"])
    assert job["status"] == "done"
    assert "not configured" in job["summary"]["llm_enrich"]["note"]
    assert job["skipped"] == 1


def test_conflicts_step_and_dry_run(db, admin):
    old = db.save(project="RpC", category="architecture", content="Background jobs run on Hangfire.", source="project_file", user=admin)
    new = db.save(
        project="RpC", category="architecture", content="Background jobs migrated to Quartz; Hangfire removed.",
        source="project_file", user=admin,
    )
    dry = _run(db, "RpC", ["conflicts"], dry_run=True)
    assert dry["changed"] >= 1
    assert db.conflict_link_between(old.id, new.id) is None
    job = _run(db, "RpC", ["conflicts"])
    assert job["changed"] >= 1
    assert db.conflict_link_between(old.id, new.id) is not None
    assert db.get(old.id).status == "active"


def test_embeddings_and_quality_steps(db, admin):
    m = db.save(project="RpE", category="database", content="Tables use snake_case.", user=admin)
    with db.connect() as conn:
        conn.execute("UPDATE memories SET embedding = NULL, embedding_status = 'failed' WHERE id = %s", (m.id,))
        conn.commit()
    job = _run(db, "RpE", ["embeddings", "quality"])
    assert job["summary"]["embeddings"]["changed"] == 1
    with db.connect() as conn:
        st = conn.execute("SELECT embedding_status FROM memories WHERE id = %s", (m.id,)).fetchone()
    assert st["embedding_status"] == "ready"
    prof = db.get_learning_profile(m.id)
    assert prof is not None and prof.quality is not None and 0 < prof.quality <= 1
    again = _run(db, "RpE", ["embeddings", "quality"])
    assert again["changed"] == 0


def test_one_active_job_per_project_and_all_blocks(db, admin):
    db.save(project="RpA", category="api", content="A fact.", user=admin)
    db.save(project="RpB", category="api", content="B fact.", user=admin)
    a = reprocess.create_job(db, "RpA", ["backfill"], user=admin)
    with pytest.raises(reprocess.JobConflictError):
        reprocess.create_job(db, "RpA", ["backfill"], user=admin)
    with pytest.raises(reprocess.JobConflictError):
        reprocess.create_job(db, "", ["backfill"], user=admin)
    reprocess.create_job(db, "RpB", ["backfill"], user=admin)
    assert reprocess.request_cancel(db, a["id"], user=admin)["status"] == "cancelled"
    for j in reprocess.list_jobs(db, user=admin):
        if j["status"] == "queued":
            reprocess.request_cancel(db, j["id"], user=admin)
    everything = reprocess.create_job(db, "", ["backfill"], user=admin)
    assert everything["project"] == "*"
    with pytest.raises(reprocess.JobConflictError):
        reprocess.create_job(db, "RpA", ["backfill"], user=admin)
    with pytest.raises(Exception):
        reprocess.create_job(db, "NoSuchProject", ["backfill"], user=admin)
    with pytest.raises(Exception):
        reprocess.validate_steps(["backfill", "rm_rf"])


def test_cancel_running_job(db, admin):
    for i in range(3):
        db.save(project="RpX", category="api", content=f"Fact number {i} about queues.", user=admin)
    job = reprocess.create_job(db, "RpX", ["backfill", "quality"], user=admin)

    def on_progress(_p):
        reprocess.request_cancel(db, job["id"], user=admin)

    final = reprocess.run_job(db, job["id"], on_progress=on_progress)
    assert final["status"] == "cancelled"
    assert "quality" not in final["summary"]


def test_stale_job_expires_and_resumes(db, admin):
    m = db.save(project="RpS", category="architecture", content="Monolith first.", user=admin)
    _make_legacy(db, m.id)
    job = reprocess.create_job(db, "RpS", ["backfill"], user=admin)
    with db.connect() as conn:
        conn.execute(
            "UPDATE memory_reprocess_jobs SET status = 'running', heartbeat_at = '2000-01-01T00:00:00Z' "
            "WHERE id = %s",
            (job["id"],),
        )
        conn.commit()
    fresh = reprocess.create_job(db, "RpS", ["quality"], dry_run=True, user=admin)
    assert reprocess.get_job(db, job["id"])["status"] == "failed"
    reprocess.request_cancel(db, fresh["id"], user=admin)
    reprocess.prepare_resume(db, job["id"], user=admin)
    done = reprocess.run_job(db, job["id"])
    assert done["status"] == "done" and done["changed"] == 1


def test_non_admin_forbidden_everywhere(db, admin):
    db.save(project="RpACL", category="api", content="ACL fact.", user=admin)
    user, token = db.create_user("rpuser", role="user", projects=["RpACL"])
    with pytest.raises(ForbiddenError):
        reprocess.create_job(db, "RpACL", ["backfill"], user=user)

    from central_brain.auth import reset_current_user, set_current_user
    from central_brain.server import (
        configure,
        create_app,
        memory_reprocess,
        memory_reprocess_status,
    )

    configure(db)
    tok = set_current_user(user)
    try:
        assert "error" in json.loads(memory_reprocess(project="RpACL"))
        assert "error" in json.loads(memory_reprocess_status())
    finally:
        reset_current_user(tok)

    with TestClient(create_app(db=db)) as client:
        h = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/admin/reprocess", headers=h).status_code == 403
        assert client.post("/api/admin/reprocess", headers=h, json={"project": "RpACL"}).status_code == 403
        assert client.get("/api/admin/reprocess/1", headers=h).status_code == 403
        assert client.post("/api/admin/reprocess/1/cancel", headers=h).status_code == 403
        page = client.get("/projects", headers=h)
        assert "js-reprocess" not in page.text


def test_api_and_mcp_admin_flow(db, admin, admin_token):
    m = db.save(project="RpApi", category="architecture", content="Events via outbox.", user=admin)
    _make_legacy(db, m.id)
    from central_brain.server import (
        configure,
        create_app,
        memory_reprocess,
        memory_reprocess_status,
    )

    with TestClient(create_app(db=db)) as client:
        h = {"Authorization": f"Bearer {admin_token}"}
        page = client.get("/projects", headers=h)
        assert "Reprocess all projects" in page.text and "reprocessModal" in page.text
        r = client.post("/api/admin/reprocess", headers=h, json={"project": "RpApi", "steps": ["backfill"]})
        assert r.status_code == 202
        job_id = r.json()["job"]["id"]
        status = None
        for _ in range(100):
            status = client.get(f"/api/admin/reprocess/{job_id}", headers=h).json()["job"]
            if status["status"] in ("done", "failed", "cancelled"):
                break
            time.sleep(0.1)
        assert status["status"] == "done" and status["changed"] == 1
        listing = client.get("/api/admin/reprocess", headers=h).json()
        assert listing["jobs"][0]["id"] == job_id
        assert "backfill" in listing["default_steps"]
        bad = client.post("/api/admin/reprocess", headers=h, json={"steps": ["nope"]})
        assert bad.status_code == 400
        assert client.get("/api/admin/reprocess/999999", headers=h).status_code == 404

    from central_brain.auth import reset_current_user, set_current_user

    configure(db)
    tok = set_current_user(admin)
    try:
        started = json.loads(memory_reprocess(project="RpApi", steps=["backfill"], dry_run=True))
        jid = started["job"]["id"]
        for _ in range(100):
            st = json.loads(memory_reprocess_status(job_id=jid))["job"]
            if st["status"] in ("done", "failed", "cancelled"):
                break
            time.sleep(0.1)
        assert st["status"] == "done" and st["dry_run"]
        assert json.loads(memory_reprocess_status())["jobs"]
    finally:
        reset_current_user(tok)
