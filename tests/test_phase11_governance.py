"""Phase 11.5: Gmail label-only connector (mocked HTTP) + governance MVP."""

from __future__ import annotations

import base64
import json
import os
from urllib.parse import urlparse

import httpx
import psycopg
import pytest
from central_brain.capabilities.connectors import pipeline
from central_brain.capabilities.connectors.gmail import GmailAdapter, strip_quotes_and_signature
from central_brain.models import ForbiddenError, ValidationError


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    monkeypatch.setenv("CENTRALBRAIN_RETENTION_AUTO", "off")
    monkeypatch.setenv("CENTRALBRAIN_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setenv("CENTRALBRAIN_EXPORTS_DIR", str(tmp_path / "exports"))
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "gmail.json").write_text(
        json.dumps({"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}), encoding="utf-8")
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    pipeline.reset_slots(2)


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


MSGS = {
    "m1": {"payload": {"headers": [{"name": "From", "value": "Karim <karim@example.org>"},
                                   {"name": "To", "value": "ops@example.org"},
                                   {"name": "Subject", "value": "Refund rule for karim@example.org"}],
                       "mimeType": "multipart/mixed", "parts": [
                           {"mimeType": "text/plain", "body": {"data": _b64(
                               "Refunds go back to the card within seven working days. Call +8801711223344.\n\n"
                               "-- \nKarim, Ops\n")}},
                           {"mimeType": "application/pdf", "filename": "invoice.pdf", "body": {"attachmentId": "a1"}}]}},
    "m2": {"payload": {"headers": [{"name": "Subject", "value": "Courier"}], "mimeType": "text/html",
                       "body": {"data": _b64("<p>Use Pathao for Dhaka parcels under two kilograms.</p>"
                                             "<p>On Mon, Rahim wrote:</p><p>&gt; old text</p>")}}},
}


def _gmail_handler(state):
    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        state["calls"].append(p)
        if p == "/token":
            return httpx.Response(200, json={"access_token": "at"})
        assert req.headers["authorization"] == "Bearer at"
        if p.endswith("/labels"):
            return httpx.Response(200, json={"labels": [{"id": "INBOX", "name": "INBOX", "type": "system"},
                                                        {"id": "Label_7", "name": "CentralBrain", "type": "user"}]})
        if p.endswith("/messages"):
            assert req.url.params["labelIds"] == "Label_7"
            return httpx.Response(200, json={"messages": [{"id": m} for m in state["ids"]]})
        mid = p.rsplit("/", 1)[-1]
        return httpx.Response(200, json=MSGS[mid])
    return handler


def test_gmail_adapter_label_only_and_privacy():
    state = {"calls": [], "ids": ["m1", "m2"]}
    ad = GmailAdapter({}, "gmail.json", client=httpx.Client(transport=httpx.MockTransport(_gmail_handler(state))),
                      sleep=lambda s: None)
    listing = ad.list_changed({}, 50)
    assert [i.external_id for i in listing.items] == ["m1", "m2"] and listing.complete
    one = ad.load(listing.items[0])
    assert "karim@example.org" not in one.title and one.title.startswith("Email: Refund rule")
    assert "Karim, Ops" not in one.text and "ops@example.org" not in one.text and "invoice" not in one.text
    two = ad.load(listing.items[1])
    assert "Pathao" in two.text and "old text" not in two.text
    assert ad.list_changed({"m1": "1", "m2": "1"}, 50).items == []
    for bad in ("INBOX", "sent", "x" * 200):
        with pytest.raises(ValidationError):
            GmailAdapter({"label": bad}, "gmail.json")
    assert strip_quotes_and_signature("a\n> quoted\nb\nOn Tue, X wrote:\nold") == "a\nb"


def test_gmail_missing_label():
    def handler(req):
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "at"})
        return httpx.Response(200, json={"labels": []})

    ad = GmailAdapter({"label": "CentralBrain"}, "gmail.json", client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ValidationError, match="not found"):
        ad.list_changed({}, 10)


def test_gmail_connector_end_to_end_drafts_only(db, admin_token, monkeypatch):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Shop")
    with pytest.raises(ValidationError):
        db.create_connector(name="gm0", kind="gmail", project="Shop", config={}, actor=admin)
    c = db.create_connector(name="gm", kind="gmail", project="Shop", config={"label": "CentralBrain"},
                            secret_ref="gmail.json", actor=admin, rate_per_min=10000)
    assert c["status"] == "paused"
    state = {"calls": [], "ids": ["m1", "m2"]}
    transport = httpx.MockTransport(_gmail_handler(state))
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real(transport=transport))
    out = pipeline.run_connector(db, c["id"])
    assert out["status"] == "done" and out["counts"]["drafted"] >= 2 and out["counts"]["redacted"] >= 1
    with db.connect() as conn:
        blob = json.dumps([dict(r) for r in conn.execute(
            "SELECT d.content, ci.title FROM memory_drafts d JOIN connector_items ci ON ci.draft_id = d.id").fetchall()])
        assert conn.execute("SELECT COUNT(*) n FROM memories WHERE source='connector'").fetchone()["n"] == 0
    for raw in ("karim@example.org", "ops@example.org", "+8801711223344", "Karim, Ops"):
        assert raw not in blob
    assert not any("/attachments/" in p for p in state["calls"])
    state["ids"] = ["m2"]  # m1 unlabelled -> deleted at source
    out2 = pipeline.run_connector(db, c["id"])
    assert out2["counts"]["files"] == 0


# --- governance -------------------------------------------------------------------


@pytest.fixture()
def gov(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    for p in ("Acme", "Other"):
        db.create_project(p)
    lead, lead_tok = db.create_user("g-lead", role="user")
    db.assign_project(lead.id, "Acme", "admin")
    reader, reader_tok = db.create_user("g-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    m1 = db.save("Acme", "decision", "Acme invoices are due within 30 days of delivery.", user=admin)
    m2 = db.save("Acme", "business_rule", "Acme billing contact is billing@acme.example and +8801911000222.", user=admin)
    o1 = db.save("Other", "decision", "Other space keeps its weekly report on Fridays.", user=admin)
    return {"admin": admin, "admin_tok": admin_token, "lead": db.get_user_by_id(lead.id), "lead_tok": lead_tok,
            "reader": db.get_user_by_id(reader.id), "reader_tok": reader_tok, "m1": m1, "m2": m2, "o1": o1}


def _draft(db, project, content, age_days=0):
    d = db.create_memory_draft(project=project, category="business_rule", content=content, importance=3, source="connector",
                               candidate_reason="t", action="SAVE", decision_reason="t", confidence=0.8,
                               existing_memory_id=None, related_json="[]", llm_model=None, user_id=None)
    if age_days:
        with db.connect() as conn:
            conn.execute("UPDATE memory_drafts SET created_at = %s WHERE id = %s", ("2020-01-01T00:00:00Z", d.id))
            conn.commit()
    return d


def test_rights(db, gov):
    assert db.can_govern_space(gov["admin"], "Acme")
    assert db.can_govern_space(gov["lead"], "Acme") and not db.can_govern_space(gov["lead"], "Other")
    assert not db.can_govern_space(gov["reader"], "Acme")
    with pytest.raises(ForbiddenError):
        db.export_space("Acme", actor=gov["reader"])
    with pytest.raises(ForbiddenError):
        db.delete_space_preview("Acme", actor=gov["lead"])  # Project admin may not delete
    assert db.governed_spaces(gov["lead"]) == ["Acme"]


def test_retention_preview_apply_never_deletes_memories(db, gov):
    old = _draft(db, "Acme", "Old pending draft about pricing tiers.", age_days=999)
    new = _draft(db, "Acme", "Fresh pending draft about delivery slots.")
    with db.connect() as conn:
        conn.execute("UPDATE memories SET source='connector', created_at='2020-01-01T00:00:00Z' WHERE id=%s", (gov["m1"].id,))
        conn.execute("INSERT INTO memory_search_logs (project, query, mode, category, hit_count, result_ids, latency_ms, "
                     "source, error, created_at) VALUES ('Acme','q','hybrid','',0,'[]'::jsonb,1,'api','','2020-01-01T00:00:00Z')")
        conn.commit()
    with pytest.raises(ValidationError):
        db.set_space_policy("Acme", actor=gov["lead"], pending_draft_days="0.5")
    with pytest.raises(ForbiddenError):
        db.set_space_policy("Acme", actor=gov["reader"], pending_draft_days=30)
    db.set_space_policy("Acme", actor=gov["lead"], pending_draft_days=30, connector_memory_days=365, log_days=90)
    with db.connect() as conn:
        before = conn.execute("SELECT COUNT(*) n FROM memories").fetchone()["n"]
    prev = db.apply_retention("Acme", actor=gov["lead"], dry_run=True)
    assert prev == {"drafts_rejected": 1, "connector_memories_expired": 1, "logs_pruned": 1}
    assert db.get_memory_draft(old.id).status == "pending"
    assert db.run_auto_retention() == {}  # auto is off
    done = db.apply_retention("Acme", actor=gov["lead"], dry_run=False)
    assert done == prev
    assert db.get_memory_draft(old.id).status == "rejected" and db.get_memory_draft(new.id).status == "pending"
    assert db.get(gov["m1"].id) is not None and db.get(gov["m1"].id).valid_until
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) n FROM memories").fetchone()["n"] == before
    acts = [a["action"] for a in db.list_governance_actions("Acme")]
    assert acts[:2] == ["retention_apply", "retention_preview"]


def test_auto_retention_when_enabled(db, gov, monkeypatch):
    _draft(db, "Acme", "Very old pending draft about returns.", age_days=999)
    db.set_space_policy("Acme", actor=gov["admin"], pending_draft_days=10)
    monkeypatch.setenv("CENTRALBRAIN_RETENTION_AUTO", "on")
    res = db.run_auto_retention()
    assert res["Acme"]["drafts_rejected"] == 1
    assert db.list_governance_actions("Acme")[0]["trigger"] == "schedule"


def test_pii_report_counts_only(db, gov):
    _draft(db, "Acme", "Pending draft says call 01711223344 for pickups.")
    rep = db.pii_report("Acme", actor=gov["lead"])
    assert rep["residual"]["memories"].get("email") == 1 and gov["m2"].id in rep["residual_ids"]["memories"]
    assert rep["residual"]["drafts"] and rep["scanned"]["memories"] == 2
    dumped = json.dumps(rep)
    assert "billing@acme.example" not in dumped and "invoices are due" not in dumped
    with pytest.raises(ForbiddenError):
        db.pii_report("Acme", actor=gov["reader"])


def test_access_review(db, gov):
    rep = db.access_review("Acme", actor=gov["lead"])
    names = {p["username"]: p for p in rep["principals"]}
    assert names["g-lead"]["scope"] == "admin" and "direct" in names["g-lead"]["via"]
    assert names["g-reader"]["scope"] == "read"
    assert "never used" in names["g-reader"]["flags"]
    assert isinstance(rep["teams"], list) and rep["flagged"] >= 1
    assert all(p["username"] != "g-nobody" for p in rep["principals"])


def test_export_and_confirmed_delete(db, gov, tmp_path):
    exp = db.export_space("Acme", actor=gov["lead"])
    assert exp["counts"]["memories"] == 2 and all("embedding" not in m for m in exp["memories"])
    _draft(db, "Acme", "Pending draft to be deleted with the space.")
    admin = gov["admin"]
    with pytest.raises(ValidationError):
        db.delete_space_data("Acme", actor=admin, confirm="acme", acknowledge=True)
    with pytest.raises(ValidationError):
        db.delete_space_data("Acme", actor=admin, confirm="Acme", acknowledge=False)
    with pytest.raises(ForbiddenError):
        db.delete_space_data("Acme", actor=gov["lead"], confirm="Acme", acknowledge=True)
    assert db.get(gov["m1"].id) is not None
    prev = db.delete_space_preview("Acme", actor=admin)
    assert prev["memories"] == 2 and prev["memory_drafts"] == 1
    res = db.delete_space_data("Acme", actor=admin, confirm="Acme", acknowledge=True)
    assert res["counts"]["memories"] == 2 and res["counts"]["memory_drafts"] == 1
    assert (tmp_path / "exports" / res["export_file"]).is_file()
    snap = json.loads((tmp_path / "exports" / res["export_file"]).read_text(encoding="utf-8"))
    assert snap["counts"]["memories"] == 2
    assert db.get(gov["m1"].id) is None and db.get(gov["o1"].id) is not None
    assert db.get_project_by_name("Acme") is not None
    assert db.effective_project_scopes(gov["lead"]).get("Acme") == "admin"
    assert db.list_governance_actions("Acme")[0]["action"] == "delete"


def test_governance_ui(db, gov):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    with TestClient(create_app(db=db)) as client:
        ha = {"Authorization": f"Bearer {gov['admin_tok']}"}
        hl = {"Authorization": f"Bearer {gov['lead_tok']}"}
        hr = {"Authorization": f"Bearer {gov['reader_tok']}"}
        assert client.get("/admin/governance", headers=hl).status_code == 200
        page = client.get("/governance/Acme", headers=ha)
        assert page.status_code == 200 and "Delete this space" in page.text and "billing@acme.example" not in page.text
        lp = client.get("/governance/Acme", headers=hl)
        assert lp.status_code == 200 and "Delete this space" not in lp.text
        assert client.get("/governance/Acme", headers=hr).status_code == 403
        assert client.get("/governance/Other", headers=hl).status_code == 403
        r = client.get("/governance/Acme/export", headers=hl)
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
        assert "g-reader" in client.get("/governance/Acme/access.csv", headers=hl).text
        r = client.post("/governance/Acme/policy", data={"pending_draft_days": "30"}, headers=hl, follow_redirects=False)
        assert r.status_code == 303 and "message" in r.headers["location"]
        r = client.post("/governance/Acme/retention", data={"mode": "preview"}, headers=hl, follow_redirects=False)
        assert r.status_code == 303
        assert client.post("/governance/Acme/delete", data={"confirm": "Acme", "acknowledge": "yes"},
                           headers=hl, follow_redirects=False).status_code == 403
        r = client.post("/governance/Acme/delete", data={"confirm": "nope"}, headers=ha, follow_redirects=False)
        assert "error=" in r.headers["location"] and db.get(gov["m1"].id) is not None
        r = client.post("/governance/Acme/delete", data={"confirm": "Acme", "acknowledge": "yes"}, headers=ha,
                        follow_redirects=False)
        assert r.status_code == 303 and db.get(gov["m1"].id) is None


def test_migration_0007_rules_and_rollback_stamp(monkeypatch):
    from alembic import command
    from central_brain.db import migrate

    dsn = (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p115_mig"
    u = urlparse(dsn)
    with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    url = u._replace(path=f"/{name}").geturl()
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        command.downgrade(cfg, "0006_connectors")
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            conn.execute("INSERT INTO space_policies (project, log_days) VALUES ('P', 30)")
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0006_connectors")
        assert migrate.rollback_stamp(url, "0006_connectors") == "0006_connectors"
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM space_policies").fetchone()[0] == 1
        assert migrate.rollback_stamp(url, "0005_bots_tokens") == "0005_bots_tokens"
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
    finally:
        with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
