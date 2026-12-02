"""2.0 Phase 1 UI: claim fields, verify, conflicts panel, history, search why, eval lab page."""

from __future__ import annotations

import pytest
from central_brain.intelligence.conflicts import after_write
from central_brain.server import create_app
from starlette.testclient import TestClient


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


@pytest.fixture()
def client(db):
    with TestClient(create_app(db=db)) as c:
        yield c


@pytest.fixture()
def h(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


def test_new_memory_form_saves_claim_fields(db, admin, client, h):
    db.ensure_project("UiClaims")
    page = client.get("/memories/new", headers=h)
    assert 'name="scope"' in page.text and 'name="evidence_kind"' in page.text
    r = client.post(
        "/memories/new",
        headers=h,
        data={
            "project": "UiClaims",
            "category": "architecture",
            "importance": "3",
            "source": "developer_confirmed",
            "content": "Legacy app uses the repository pattern.",
            "scope": "legacy MVC app",
            "stability": "stable",
            "evidence_kind": "approved_doc",
            "evidence_ref": "docs/adr/007.md",
            "evidence_excerpt": "",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    mid = int(r.headers["location"].split("/memories/")[1].split("?")[0])
    mem = db.get(mid)
    assert mem.scope == "legacy MVC app" and mem.stability == "stable"
    assert mem.evidence[0]["kind"] == "approved_doc"


def test_show_panels_verify_and_edit_reason(db, admin, client, h):
    m = db.save(project="UiClaims", category="api", content="Orders API is REST.", user=admin)
    page = client.get(f"/memories/{m.id}", headers=h)
    assert "Claim &amp; evidence" in page.text and "History" in page.text
    assert f'/memories/{m.id}/verify' in page.text

    r = client.post(
        f"/memories/{m.id}/verify",
        headers=h,
        data={"status": "verified", "evidence_kind": "code_change", "evidence_ref": "src/orders.py", "reason": "checked"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "error" not in r.headers["location"]
    fresh = db.get(m.id)
    assert fresh.verification_status == "verified" and fresh.evidence[0]["ref"] == "src/orders.py"

    r = client.post(
        f"/memories/{m.id}/update",
        headers=h,
        data={"content": "Orders API is REST (JSON).", "importance": "3", "status": "active",
              "scope": "public API", "stability": "moderate", "reason": "clarify format"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "error" not in r.headers["location"]
    assert db.get(m.id).scope == "public API"
    versions = db.list_memory_versions(m.id)
    assert versions[0].reason == "clarify format"
    page = client.get(f"/memories/{m.id}", headers=h)
    assert "clarify format" in page.text


def test_conflict_panel_and_dismiss(db, admin, client, h):
    old = db.save(project="UiConf", category="architecture", content="Background jobs run on Hangfire.", source="project_file", user=admin)
    new = db.save(
        project="UiConf", category="architecture", content="Background jobs migrated to Quartz; Hangfire removed.",
        source="project_file", user=admin,
    )
    found = after_write(db, new)
    link_id = found[0]["link_id"]
    page = client.get(f"/memories/{old.id}", headers=h)
    assert "Open conflicts" in page.text and f"/conflicts/{link_id}/resolve" in page.text
    r = client.post(
        f"/memories/{old.id}/conflicts/{link_id}/resolve",
        headers=h,
        data={"resolution": "dismiss"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "error" not in r.headers["location"]
    assert db.get_memory_link(link_id).status == "dismissed"
    assert "Open conflicts" not in client.get(f"/memories/{old.id}", headers=h).text


def test_search_page_shows_why(db, admin, client, h):
    db.save(project="UiWhy", category="database", content="Invoices are stored in PostgreSQL.", user=admin)
    page = client.get("/search", headers=h, params={"q": "invoices postgresql", "project": "UiWhy"})
    assert "Why this memory?" in page.text


def test_eval_page_flow(db, admin, client, h):
    m = db.save(project="UiEval", category="database", content="Invoices are stored in PostgreSQL.", user=admin)
    page = client.get("/eval", headers=h, params={"project": "UiEval"})
    assert page.status_code == 200 and "Golden questions" in page.text
    r = client.post(
        "/eval/questions",
        headers=h,
        data={"project": "UiEval", "question": "invoices postgresql", "expected_memory_ids": f"#{m.id}", "tags": "db"},
        follow_redirects=False,
    )
    assert "message" in r.headers["location"]
    r = client.post("/eval/run", headers=h, data={"project": "UiEval", "ranker": "both"}, follow_redirects=False)
    assert "message" in r.headers["location"]
    page = client.get("/eval", headers=h, params={"project": "UiEval"})
    assert "recall@5" in page.text and "legacy" in page.text


def test_verify_forbidden_for_unassigned_user(db, admin, client):
    m = db.save(project="UiSecret", category="api", content="Private fact.", user=admin)
    _u, token = db.create_user("uiclaimsuser", role="user", projects=["UiOther"])
    db.ensure_project("UiOther")
    r = client.post(
        f"/memories/{m.id}/verify",
        headers={"Authorization": f"Bearer {token}"},
        data={"status": "verified"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert db.get(m.id).verification_status == "unverified"
