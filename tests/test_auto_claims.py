"""Auto-run claim enrichment: write listener, on-view queue, button, schedule, hash gate."""

from __future__ import annotations

from urllib.parse import unquote

import pytest
from central_brain.intelligence import auto_claims, reprocess
from starlette.testclient import TestClient


class FakeEnricher:
    def __init__(self, out):
        self.out = out
        self.calls: list[int] = []

    def enrich(self, memory):
        self.calls.append(memory.id)
        return dict(self.out)


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


@pytest.fixture()
def auto(db, monkeypatch):
    monkeypatch.setenv("MEMORY_AUTO_CLAIMS", "true")
    monkeypatch.setenv("MEMORY_AUTO_CLAIMS_DELAY_SEC", "3600")
    auto_claims.reset()
    fake = FakeEnricher({"scope": "new services", "confidence": 0.9})
    auto_claims.set_enricher(fake)
    yield fake
    listener = getattr(db, "_auto_claims_listener", None)
    if listener is not None:
        db.remove_write_listener(listener)
    auto_claims.set_enricher(None)
    auto_claims.reset()


def test_on_save_enqueues_fills_and_edit_requeues(db, admin, auto):
    auto_claims.install(db)
    m = db.save(project="Ac", category="api", content="Webhooks retry 3 times.", user=admin)
    assert auto_claims.pending(m.id)
    assert auto_claims.drain(db) == 1
    got = db.get(m.id)
    assert got.scope == "new services"
    assert auto.calls == [m.id]
    assert not db.claims_pending(m.id)
    assert not auto_claims.pending(m.id), "reprocess_enrich write must not re-enqueue"

    db.update(m.id, content="Webhooks retry 5 times with backoff.", user=admin)
    assert auto_claims.pending(m.id)
    assert db.claims_pending(m.id)
    auto_claims.drain(db)
    assert auto.calls == [m.id, m.id]


def test_hash_gate_skips_llm_on_view_and_schedule(db, admin, auto):
    auto.out = {"scope": "x", "confidence": 0.2}
    m = db.save(project="AcG", category="api", content="Rate limit is 100 rpm.", user=admin)
    assert auto_claims.maybe_enqueue_on_view(db, m.id)
    auto_claims.drain(db)
    assert auto.calls == [m.id]
    assert db.get(m.id).scope == ""
    assert not db.claims_pending(m.id)

    auto_claims.reset()
    assert not auto_claims.maybe_enqueue_on_view(db, m.id)

    job = auto_claims.run_scheduled(db, background=False)
    assert job is not None and job["status"] == "done" and job["pending_only"]
    assert auto.calls == [m.id]
    assert any(j["pending_only"] for j in reprocess.list_jobs(db))

    manual = reprocess.submit(db, "AcG", ["llm_enrich"], background=False, enricher=auto)
    assert manual["status"] == "done" and not manual["pending_only"]
    assert auto.calls == [m.id, m.id]


def test_schedule_skips_when_manual_job_active(db, admin, auto):
    db.save(project="AcS", category="api", content="A fact.", user=admin)
    reprocess.create_job(db, "AcS", ["backfill"], user=admin)
    assert auto_claims.run_scheduled(db, background=False) is None


def test_developer_confirmed_fills_scope_but_never_evidence(db, admin, auto):
    auto.out = {"scope": "new services", "evidence_kind": "code_change", "confidence": 0.9}
    auto_claims.install(db)
    dev = db.save(
        project="AcD", category="api", content="Webhooks are signed.",
        source="developer_confirmed", user=admin,
    )
    auto_claims.drain(db)
    got = db.get(dev.id)
    assert got.scope == "new services" and got.evidence == []
    assert got.source == "developer_confirmed"
    assert auto.calls == [dev.id]
    assert not auto_claims.maybe_enqueue_on_view(db, dev.id), "already checked for this content"


def test_ignored_change_kinds(db, admin, auto):
    m = db.save(project="AcK", category="api", content="Health endpoint is /healthz.", user=admin)
    for kind in ("reprocess_enrich", "auto_claims", "status", "superseded"):
        auto_claims.on_write(db, m.id, kind)
        assert not auto_claims.pending(m.id), kind
    auto_claims.on_write(db, m.id, "update")
    assert auto_claims.pending(m.id)


def test_on_view_requires_llm(db, admin, auto, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    auto_claims.set_enricher(None)
    m = db.save(project="AcL", category="api", content="Queue is RabbitMQ.", user=admin)
    assert not auto_claims.maybe_enqueue_on_view(db, m.id)
    results = auto_claims.run_for_memory(db, m.id, force=True)
    assert results["llm_enrich"]["outcome"] == "skipped"
    assert "not configured" in results["llm_enrich"]["detail"]


def test_button_status_and_view_notice(db, admin, admin_token, auto):
    from central_brain.server import create_app

    other, other_token = db.create_user("acother", role="user", projects=["AcOther"])
    with TestClient(create_app(db=db)) as client:
        h = {"Authorization": f"Bearer {admin_token}"}
        m = db.save(project="AcUi", category="api", content="Uploads go to S3.", user=admin)
        assert auto_claims.pending(m.id)

        page = client.get(f"/memories/{m.id}", headers=h)
        assert page.status_code == 200
        assert "Auto-fill" in page.text and "Auto-analysing claim" in page.text

        r = client.post(f"/memories/{m.id}/auto-claims", headers=h, follow_redirects=False)
        assert r.status_code == 303
        loc = unquote(r.headers["location"])
        assert "Auto-fill" in loc and "llm_enrich: changed" in loc
        assert db.get(m.id).scope == "new services"

        auto_claims.reset()
        st = client.get(f"/memories/{m.id}/auto-claims/status", headers=h)
        assert st.json() == {"pending": False}
        page = client.get(f"/memories/{m.id}", headers=h)
        assert "Auto-analysing claim" not in page.text

        oh = {"Authorization": f"Bearer {other_token}"}
        denied = client.post(f"/memories/{m.id}/auto-claims", headers=oh, follow_redirects=False)
        assert "error=" in denied.headers["location"]
        assert client.get(f"/memories/{m.id}/auto-claims/status", headers=oh).status_code == 404
