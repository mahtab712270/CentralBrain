"""Wave B 4.4.0: in-app notifications (sources, per-user isolation, read state, API, MCP, migration)."""

from __future__ import annotations

import json
import os
from datetime import date
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.intelligence.memory import MemoryIntelligence
from central_brain.server import create_app
from central_brain.tools import notifications as n_tools
from starlette.testclient import TestClient

NOTES = """## Action items
- Rahim to migrate staging by 2026-12-03
"""


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    from central_brain.db.notifications import reset_refresh_cache

    reset_refresh_cache()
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
    writer, w_tok = db.create_user("n-writer", role="user", display_name="Nila Writer")
    db.assign_project(writer.id, "Acme", "write")
    reader, r_tok = db.create_user("n-reader", role="user", display_name="Nur Reader")
    db.assign_project(reader.id, "Acme", "read")
    padmin, p_tok = db.create_user("n-padmin", role="user", display_name="Pavel Admin")
    db.assign_project(padmin.id, "Acme", "admin")
    studio, s_tok = db.create_user("n-studio", role="user", display_name="Sabe Studio")
    db.assign_project(studio.id, "Studio", "admin")
    return {
        "admin": admin, "admin_tok": admin_token,
        "writer": db.get_user_by_id(writer.id), "w_tok": w_tok,
        "reader": db.get_user_by_id(reader.id), "r_tok": r_tok,
        "padmin": db.get_user_by_id(padmin.id),
        "studio": db.get_user_by_id(studio.id), "s_tok": s_tok,
    }


def _kinds(rows):
    return sorted({r["kind"] for r in rows})


def test_sources_and_isolation(db, org):
    rec = db.ingest_meeting(org["writer"], project="Acme", title="Sync", data=NOTES, occurred_on="2026-12-01")
    # drafts pending -> writer and project admin are told; reader and other space are not
    assert db.refresh_notifications(org["writer"], force=True, today=date(2026, 12, 2)) >= 1
    w = db.list_notifications(org["writer"], refresh=False)
    assert _kinds(w) == ["draft_review"] and w[0]["project"] == "Acme" and w[0]["href"] == "/memories/drafts"
    db.refresh_notifications(org["reader"], force=True)
    assert db.list_notifications(org["reader"], refresh=False) == []
    db.refresh_notifications(org["studio"], force=True)
    assert db.list_notifications(org["studio"], refresh=False) == []
    # idempotent
    assert db.refresh_notifications(org["writer"], force=True, today=date(2026, 12, 2)) == 0
    # confirm the action item -> due within 3 days
    item = rec["items"][0]
    MemoryIntelligence(db).confirm_draft(item["draft_id"], user=org["writer"])
    db.refresh_notifications(org["writer"], force=True, today=date(2026, 12, 2))
    due = [r for r in db.list_notifications(org["writer"], refresh=False) if r["kind"] == "action_due"]
    assert len(due) == 1 and due[0]["title"].startswith("Due soon") and due[0]["href"] == f"/meetings/{rec['id']}"
    # stale code link
    mem = db.save("Acme", "decision", "Refund handler lives in RefundService.", user=org["admin"])
    with db.connect() as conn:
        conn.execute("INSERT INTO code_sources (project, name) VALUES ('Acme', 'acme-web') ON CONFLICT DO NOTHING")
        src = conn.execute("SELECT id FROM code_sources WHERE project = 'Acme' LIMIT 1").fetchone()
        ent = conn.execute(
            "INSERT INTO code_entities (project, source_id, kind, name, qualified_name, path) "
            "VALUES ('Acme', %s, 'class', 'RefundService', 'RefundService', 'a.cs') RETURNING id",
            (src["id"],),
        ).fetchone()
        conn.execute(
            "INSERT INTO memory_code_refs (memory_id, entity_id, stale, stale_reason) VALUES (%s, %s, TRUE, 'gone')",
            (mem.id, ent["id"]),
        )
        # eval regression audit row
        conn.commit()
    db.write_audit(action="eval.regression", project="Acme", target_type="eval_run", target_id="7",
                   detail={"failures": ["recall@5"]})
    db.refresh_notifications(org["padmin"], force=True)
    assert {"stale_code_link", "eval_regression"} <= set(_kinds(db.list_notifications(org["padmin"], refresh=False)))
    db.refresh_notifications(org["writer"], force=True, today=date(2026, 12, 2))
    assert "eval_regression" not in _kinds(db.list_notifications(org["writer"], refresh=False))  # admins only
    db.refresh_notifications(org["studio"], force=True)
    assert db.list_notifications(org["studio"], refresh=False) == []


def test_read_state_is_per_user(db, org):
    db.ingest_meeting(org["writer"], project="Acme", title="Sync", data=NOTES)
    db.refresh_notifications(org["writer"], force=True)
    db.refresh_notifications(org["padmin"], force=True)
    mine = db.list_notifications(org["writer"], refresh=False)
    theirs = db.list_notifications(org["padmin"], refresh=False)
    assert mine and theirs
    with pytest.raises(KeyError):
        db.mark_notifications_read(org["writer"], theirs[0]["id"])
    assert db.mark_notifications_read(org["writer"], mine[0]["id"]) == 1
    assert db.unread_notification_count(org["writer"]) == len(mine) - 1
    assert db.unread_notification_count(org["padmin"]) == len(theirs)
    db.mark_notifications_read(org["padmin"])
    assert db.list_notifications(org["padmin"], unread_only=True, refresh=False) == []


def test_mcp_and_http(db, org):
    db.ingest_meeting(org["writer"], project="Acme", title="Sync", data=NOTES)
    got = _call(org["writer"], n_tools.notifications_list)
    assert got["count"] >= 1
    nid = got["notifications"][0]["id"]
    assert "error" in _call(org["reader"], n_tools.notifications_mark_read, notification_id=nid)
    assert _call(org["writer"], n_tools.notifications_mark_read, notification_id=nid)["marked"] == 1
    hw = {"Authorization": f"Bearer {org['w_tok']}"}
    hr = {"Authorization": f"Bearer {org['r_tok']}"}
    with TestClient(create_app(db=db)) as c:
        assert c.get("/api/notifications").status_code == 401
        assert c.get("/notifications").status_code in (401, 302, 303)
        body = c.get("/api/notifications", headers=hw).json()
        assert body["count"] >= 1 and "unread" in body
        assert c.get("/api/notifications", headers=hr).json()["count"] == 0
        assert c.post(f"/api/notifications/{nid}/read", headers=hr).status_code == 404
        page = c.get("/notifications", headers=hw)
        assert page.status_code == 200 and "awaiting review" in page.text and "Nothing is emailed" in page.text
        assert c.post("/api/notifications/read-all", headers=hw).status_code == 200
        assert c.get("/api/notifications?unread=1", headers=hw).json()["count"] == 0


def test_migration_0014_rules_and_rollback_stamp():
    from alembic import command
    from central_brain.db import migrate

    dsn = (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p19_notif_mig"
    u = urlparse(dsn)
    with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    url = u._replace(path=f"/{name}").geturl()
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        command.downgrade(cfg, "0013_playbooks")
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            uid = conn.execute(
                "INSERT INTO users (username, token_hash, role, status, created_at, updated_at) "
                "VALUES ('nu', 'h', 'user', 'active', NOW()::text, NOW()::text) RETURNING id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO notifications (user_id, kind, title, dedupe_key) VALUES (%s, 'draft_review', 't', 'k')",
                (uid,),
            )
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0013_playbooks")
        assert migrate.rollback_stamp(url, "0013_playbooks") == "0013_playbooks"
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
    finally:
        with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
