"""Wave B 4.5.0: admin analytics (aggregates only, org-admin only, no PII, no migration)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from central_brain import rbac
from central_brain.models import ForbiddenError
from central_brain.server import create_app
from starlette.testclient import TestClient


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


def _log(db, user_id, query, hits, project="Acme", source="ui", error=None):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO memory_search_logs (project, query, mode, category, hit_count, result_ids, latency_ms, "
            "user_id, source, error, created_at) VALUES (%s,%s,'hybrid','',%s,'[]'::jsonb,%s,%s,%s,%s,%s)",
            (project, query, hits, 40 + hits, user_id, source, error, now),
        )


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    a, a_tok = db.create_user("an-alpha", role="user", email="alpha@example.com")
    b, _ = db.create_user("an-beta", role="user")
    padmin, p_tok = db.create_user("an-padmin", role="user")
    db.assign_project(padmin.id, "Acme", "admin")
    for u in (a, b):
        db.assign_project(u.id, "Acme", "write")
    # 3 unanswered questions about "invoicing" from 2 people (one with an email and phone in it)
    _log(db, a.id, "How does invoicing work for rahim@example.com 01711-223344?", 0)
    _log(db, a.id, "invoicing export steps", 0)
    _log(db, b.id, "who approves invoicing refunds", 0)
    # a rare topic from one person must not surface
    _log(db, a.id, "zebrafish secretproject roadmap", 0)
    _log(db, a.id, "zebrafish secretproject roadmap again", 0)
    _log(db, a.id, "zebrafish secretproject roadmap third", 0)
    _log(db, b.id, "deploy checklist", 3, source="mcp")
    _log(db, b.id, "deploy checklist", 2, source="api", error="boom")
    return {"admin": admin, "admin_tok": admin_token, "a": db.get_user_by_id(a.id), "a_tok": a_tok,
            "padmin": db.get_user_by_id(padmin.id), "p_tok": p_tok}


def test_summary_aggregates_and_gaps(db, org):
    s = db.analytics_summary(org["admin"], days=30)
    assert s["searches"] == 7 and s["errors"] == 1 and s["abstained"] == 6
    assert s["abstain_rate"] == round(6 / 7, 3) and s["people"] == 2
    topics = {g["topic"]: g for g in s["gaps"]}
    assert topics["invoicing"]["searches"] == 3 and topics["invoicing"]["people"] == 2
    assert "zebrafish" not in topics and "secretproject" not in topics  # one person only
    blob = repr(s)
    for leak in ("rahim", "example.com", "01711", "alpha@", "How does invoicing", "refunds work"):
        assert leak not in blob
    assert {b["key"] for b in s["by_source"]} == {"ui", "mcp"}
    assert {b["key"] for b in s["by_user"]} == {"an-alpha", "an-beta"}
    assert s["by_project"][0]["key"] == "Acme"


def test_rbac_org_admin_only(db, org):
    for who in ("a", "padmin"):
        with pytest.raises(ForbiddenError):
            db.analytics_summary(org[who])


def test_api_and_ui(db, org):
    ha = {"Authorization": f"Bearer {org['admin_tok']}"}
    hp = {"Authorization": f"Bearer {org['p_tok']}"}
    with TestClient(create_app(db=db)) as c:
        assert c.get("/api/analytics").status_code == 401
        assert c.get("/admin/analytics", follow_redirects=False).status_code in (302, 303, 401)
        assert c.get("/api/analytics", headers=hp).status_code == 403
        body = c.get("/api/analytics?days=7", headers=ha).json()
        assert body["days"] == 7 and body["searches"] == 7
        page = c.get("/admin/analytics", headers=ha)
        assert page.status_code == 200 and "invoicing" in page.text and "rahim" not in page.text
        assert c.get("/admin/analytics", headers=hp).status_code == 403


def test_no_new_migration():
    from central_brain.db import migrate

    assert not any(k.startswith("0015") for k in migrate.ADDITIVE_REVISIONS)
    assert "0014_notifications" in migrate.ADDITIVE_REVISIONS


def test_nav_notifications_for_non_admin_and_analytics_for_admin(db, org):
    ha = {"Authorization": f"Bearer {org['admin_tok']}"}
    hu = {"Authorization": f"Bearer {org['a_tok']}"}
    with TestClient(create_app(db=db)) as c:
        user_page = c.get("/notifications", headers=hu).text
        assert 'href="/notifications"' in user_page and 'href="/admin/analytics"' not in user_page
        admin_page = c.get("/notifications", headers=ha).text
        assert admin_page.count('href="/notifications"') == 1 and 'href="/admin/analytics"' in admin_page
