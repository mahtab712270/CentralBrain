"""Phase 11.6: company Q&A (cited or "I don't know"), client records, leak checks."""

from __future__ import annotations

import json

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.intelligence.company_qa import DONT_KNOW, company_ask
from central_brain.models import ForbiddenError, ValidationError
from central_brain.tools import company as company_tools


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    yield
    rbac.reset_denial_cache()
    rbac.set_bot_guard(None)


def _call(user, fn, **kw):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kw))
    finally:
        reset_current_user(ctx)


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.create_project("Studio")
    with db.connect() as conn:
        conn.execute("UPDATE projects SET kind = 'shared' WHERE name = 'Studio'")
        conn.commit()
    db.save("Acme", "business_rule", "Acme invoices are payable within 15 days of the delivery note.", user=admin)
    db.save("Acme", "decision", "Acme chose bKash as the only mobile wallet for refunds.", user=admin)
    db.save("Studio", "convention", "Studio reels are exported at 1080x1920 with burned-in captions.", user=admin)
    both, both_tok = db.create_user("q-both", role="user")
    db.assign_project(both.id, "Acme", "read")
    db.assign_project(both.id, "Studio", "read")
    studio, studio_tok = db.create_user("q-studio", role="user")
    db.assign_project(studio.id, "Studio", "read")
    lead, lead_tok = db.create_user("q-lead", role="user")
    db.assign_project(lead.id, "Acme", "admin")
    return {"admin": admin, "admin_tok": admin_token, "both": db.get_user_by_id(both.id), "both_tok": both_tok,
            "studio": db.get_user_by_id(studio.id), "studio_tok": studio_tok,
            "lead": db.get_user_by_id(lead.id), "lead_tok": lead_tok}


def test_answer_is_cited_across_spaces(db, org):
    r = company_ask(db, "When are Acme invoices payable?", user=org["both"])
    assert r["status"] == "answered" and "[1]" in r["answer"]
    assert r["sources"][0]["space"] == "Acme" and r["sources"][0]["memory_id"]
    assert "15 days" in r["answer"] and r["spaces_searched"] == 2
    r2 = company_ask(db, "What resolution are Studio reels exported at?", user=org["both"])
    assert r2["status"] == "answered" and r2["sources"][0]["space"] == "Studio"


def test_no_leak_and_dont_know(db, org):
    r = company_ask(db, "When are Acme invoices payable?", user=org["studio"])
    assert r["status"] == "dont_know" and r["answer"] == DONT_KNOW
    assert all(x["space"] != "Acme" for x in r["sources"] + r["leads"])
    assert "15 days" not in json.dumps(r)
    nothing = company_ask(db, "What is the airspeed velocity of an unladen swallow?", user=org["both"])
    assert nothing["status"] == "dont_know" and nothing["sources"] == []
    nobody, _t = db.create_user("q-nobody", role="user")
    assert company_ask(db, "Acme invoices", user=db.get_user_by_id(nobody.id))["spaces_searched"] == 0
    with pytest.raises(ValidationError):
        company_ask(db, "  ", user=org["both"])
    with pytest.raises(ValidationError):
        company_ask(db, "x" * 600, user=org["both"])


def test_drafts_are_never_answers(db, org):
    db.create_memory_draft(project="Acme", category="business_rule",
                           content="Acme zebracorn discount is 40 percent for wholesale buyers.", importance=3,
                           source="connector", candidate_reason="t", action="SAVE", decision_reason="t",
                           confidence=0.8, existing_memory_id=None, related_json="[]", llm_model=None, user_id=None)
    r = company_ask(db, "What is the zebracorn discount?", user=org["both"])
    assert r["status"] == "dont_know" and "40 percent" not in json.dumps(r)


def test_bot_sees_only_its_spaces(db, org):
    bot, _tok, _space = db.create_bot("q-bot", owner_user_id=org["admin"].id, actor=org["admin"])
    db.assign_project(bot.id, "Studio", "read")
    b = db.get_user_by_id(bot.id)
    r = _call(b, company_tools.company_ask, question="When are Acme invoices payable?")
    assert r["status"] == "dont_know" and "15 days" not in json.dumps(r)
    r2 = _call(b, company_tools.company_ask, question="What resolution are Studio reels exported at?")
    assert r2["status"] == "answered"
    denied = _call(b, company_tools.client_record, client="Acme")
    assert "error" in denied


def test_client_records(db, org):
    clients = db.list_clients(user=org["both"])
    assert [c["name"] for c in clients] == ["Acme"]  # Studio is not a client space
    assert db.list_clients(user=org["studio"]) == []
    rec = db.get_client_record("Acme", user=org["both"])
    assert rec["exists"] is False and rec["can_edit"] is False
    assert rec["facts"]["memories_by_category"] == {"business_rule": 1, "decision": 1}
    assert len(rec["facts"]["recent_decisions"]) == 2
    with pytest.raises(ForbiddenError):
        db.get_client_record("Acme", user=org["studio"])
    with pytest.raises(ForbiddenError):
        db.save_client_record("Acme", actor=org["both"], status="active")
    with pytest.raises(ValidationError):
        db.save_client_record("Acme", actor=org["lead"], status="gone")
    with pytest.raises(ValidationError):
        db.save_client_record("Acme", actor=org["lead"], start_date="23/11/2026")
    saved = db.save_client_record("Acme", actor=org["lead"], display_name="Acme Ltd", status="active",
                                  industry="E-commerce", account_owner="q-lead", start_date="2025-01-15",
                                  tags="retail, priority")
    assert saved["exists"] and saved["display_name"] == "Acme Ltd" and saved["account_owner"] == "q-lead"
    assert saved["tags"] == ["retail", "priority"]
    with pytest.raises(KeyError):
        db.get_client_record("Studio", user=org["admin"])
    exp = db.export_space("Acme", actor=org["admin"])
    assert exp["client_record"][0]["display_name"] == "Acme Ltd"


def test_http_routes(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    with TestClient(create_app(db=db)) as client:
        hb = {"Authorization": f"Bearer {org['both_tok']}"}
        hs = {"Authorization": f"Bearer {org['studio_tok']}"}
        hl = {"Authorization": f"Bearer {org['lead_tok']}"}
        r = client.get("/api/ask", params={"q": "When are Acme invoices payable?"}, headers=hb)
        assert r.status_code == 200 and r.json()["status"] == "answered"
        r = client.get("/api/ask", params={"q": "When are Acme invoices payable?"}, headers=hs)
        assert r.json()["status"] == "dont_know"
        assert client.get("/api/ask", params={"q": ""}, headers=hb).status_code == 400
        assert client.get("/api/ask", params={"q": "x"}).status_code == 401
        page = client.get("/ask", params={"q": "When are Acme invoices payable?"}, headers=hb)
        assert page.status_code == 200 and "Sources" in page.text
        assert client.get("/clients", headers=hb).status_code == 200
        assert client.get("/clients/Acme", headers=hs).status_code == 403
        assert client.get("/api/clients/Acme", headers=hs).status_code == 403
        assert client.get("/api/clients/Acme", headers=hb).json()["project"] == "Acme"
        r = client.post("/clients/Acme", data={"display_name": "Acme", "status": "active"}, headers=hb,
                        follow_redirects=False)
        assert r.status_code == 403
        r = client.post("/clients/Acme", data={"display_name": "Acme", "status": "active"}, headers=hl,
                        follow_redirects=False)
        assert r.status_code == 303 and "Saved" in r.headers["location"]
        assert client.get("/api/clients", headers=hb).json()["clients"][0]["display_name"] == "Acme"
