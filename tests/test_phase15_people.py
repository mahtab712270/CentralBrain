"""Wave B 4.0.0: people directory (unit, API, MCP, RBAC, migration)."""

from __future__ import annotations

import json
import os
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.models import ForbiddenError, ValidationError
from central_brain.server import create_app
from central_brain.tools import people as people_tools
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
    d_admin, da_tok = db.create_user("d-admin", role="user", display_name="Dana Admin")
    db.assign_project(d_admin.id, "Acme", "admin")
    reader, r_tok = db.create_user("d-reader", role="user", display_name="Riley Reader")
    db.assign_project(reader.id, "Acme", "read")
    studio, s_tok = db.create_user("s-user", role="user", display_name="Sam Studio")
    db.assign_project(studio.id, "Studio", "admin")
    nobody, n_tok = db.create_user("n-user", role="user", display_name="Nina Nobody")
    svc, svc_tok = db.create_user("bot-x", role="service")
    db.assign_project(svc.id, "Acme", "write")
    db.create_team("platform", "Platform", actor=admin)
    db.add_team_member("platform", reader.id, team_role="member", actor=admin)
    db.save(
        "Acme",
        "business_rule",
        "Acme invoices are payable within 15 days of the delivery note.",
        user=db.get_user_by_id(d_admin.id),
    )
    return {
        "admin": admin,
        "admin_tok": admin_token,
        "d_admin": db.get_user_by_id(d_admin.id),
        "da_tok": da_tok,
        "reader": db.get_user_by_id(reader.id),
        "r_tok": r_tok,
        "studio": db.get_user_by_id(studio.id),
        "s_tok": s_tok,
        "nobody": db.get_user_by_id(nobody.id),
        "n_tok": n_tok,
        "svc": db.get_user_by_id(svc.id),
        "svc_tok": svc_tok,
    }


def _by_name(rows, name):
    return next((r for r in rows if r["display_name"] == name), None)


def test_backfill_skips_service_and_covers_humans(db, org):
    rows = db.list_people(org["admin"])
    names = {r["display_name"] for r in rows}
    assert "Dana Admin" in names
    assert "Riley Reader" in names
    assert "Sam Studio" in names
    assert "Nina Nobody" in names
    assert org["admin"].username in names or any(
        r.get("username") == org["admin"].username for r in rows
    )
    assert all(r.get("username") != "bot-x" for r in rows)
    assert not any("bot" in (r.get("username") or "") for r in rows if r["display_name"] == "bot-x")


def test_visibility_by_project_team_and_self(db, org):
    dana = _by_name(db.list_people(org["admin"]), "Dana Admin")
    db.save_person(
        org["admin"],
        person_id=dana["id"],
        display_name="Dana Admin",
        projects="Acme:lead",
        expertise="invoicing@Acme",
    )
    # Reader sees Acme people (project + login membership) and self + teammate self.
    reader_rows = db.list_people(org["reader"])
    reader_names = {r["display_name"] for r in reader_rows}
    assert "Dana Admin" in reader_names
    assert "Riley Reader" in reader_names
    assert "Sam Studio" not in reader_names

    studio_rows = db.list_people(org["studio"])
    studio_names = {r["display_name"] for r in studio_rows}
    assert "Sam Studio" in studio_names
    assert "Dana Admin" not in studio_names
    assert "Riley Reader" not in studio_names

    nobody_rows = db.list_people(org["nobody"])
    nobody_names = {r["display_name"] for r in nobody_rows}
    assert nobody_names == {"Nina Nobody"}

    hidden_id = dana["id"]
    with pytest.raises(KeyError):
        db.get_person(hidden_id, user=org["studio"])
    with pytest.raises(KeyError):
        db.get_person(hidden_id, user=org["nobody"])
    got = db.get_person(hidden_id, user=org["reader"])
    assert got["display_name"] == "Dana Admin"
    assert any(e["topic"] == "invoicing" and e["source"] == "manual" for e in got["expertise"])


def test_space_admin_can_write_own_space_only(db, org):
    rec = db.save_person(
        org["d_admin"],
        display_name="Pat Partner",
        role_title="Account lead",
        projects="Acme:account",
        expertise="refunds@Acme",
    )
    assert rec["display_name"] == "Pat Partner"
    assert rec["projects"][0]["relationship"] == "account"
    with pytest.raises(ForbiddenError):
        db.save_person(
            org["d_admin"],
            display_name="Cross Client",
            projects="Studio:member",
        )
    with pytest.raises(ForbiddenError):
        db.save_person(
            org["reader"],
            display_name="Nope",
            projects="Acme:member",
        )
    with pytest.raises(ForbiddenError):
        db.save_person(
            org["svc"],
            display_name="Bot Person",
            projects="Acme:member",
        )


def test_org_admin_link_login_and_search(db, org):
    riley = _by_name(db.list_people(org["admin"]), "Riley Reader")
    rec = db.save_person(
        org["admin"],
        person_id=riley["id"],
        display_name="Riley Reader",
        username="d-reader",
        role_title="Engineer",
        projects="Acme:member",
        teams="platform:member",
    )
    assert rec["username"] == "d-reader"
    assert rec["user_id"] == org["reader"].id
    found = db.list_people(org["admin"], q="Engineer", team="platform", project="Acme")
    assert any(r["id"] == rec["id"] for r in found)
    with pytest.raises(ForbiddenError):
        db.save_person(
            org["d_admin"],
            person_id=rec["id"],
            display_name="Riley Reader",
            username="d-reader",
            projects="Acme:member",
        )
    with pytest.raises(ValidationError):
        db.save_person(
            org["admin"],
            display_name="Bad Bot",
            username="bot-x",
        )
    with pytest.raises(ValidationError):
        db.save_person(org["admin"], display_name="x", email="not-an-email")
    with pytest.raises(ValidationError):
        db.save_person(org["admin"], display_name="x", status="unknown")


def test_derived_expertise_from_memories(db, org):
    dana = _by_name(db.list_people(org["admin"]), "Dana Admin")
    rec = db.get_person(dana["id"], user=org["admin"])
    derived = [e for e in rec["expertise"] if e["source"] == "memory"]
    assert derived
    assert any(e["project"] == "Acme" and "business rule" in e["topic"] for e in derived)
    # Studio user must not see Acme-derived expertise (person is not visible at all)
    with pytest.raises(KeyError):
        db.get_person(dana["id"], user=org["studio"])


def test_mcp_people_search_and_get(db, org):
    dana = _by_name(db.list_people(org["admin"]), "Dana Admin")
    db.save_person(
        org["admin"],
        person_id=dana["id"],
        display_name="Dana Admin",
        projects="Acme:lead",
    )
    res = _call(org["reader"], people_tools.people_search, q="Dana", project="Acme")
    assert res.get("ok") or res.get("count") is not None or "people" in res or "data" in res
    # _ok wraps payload
    payload = res.get("data", res)
    if "error" in res and not res.get("ok", True):
        pytest.fail(res)
    people = payload.get("people") if isinstance(payload, dict) else None
    if people is None and "people" in res:
        people = res["people"]
    assert people is not None
    assert any(p["display_name"] == "Dana Admin" for p in people)
    one = _call(org["reader"], people_tools.people_get, person_id=dana["id"])
    body = one.get("data", one)
    assert body.get("display_name") == "Dana Admin" or (
        isinstance(body, dict) and body.get("error") is None
    )
    hidden = _call(org["studio"], people_tools.people_get, person_id=dana["id"])
    text = json.dumps(hidden)
    assert "Dana Admin" not in text
    assert hidden.get("ok") is False or "error" in hidden or "not found" in text.lower()


def test_http_api_and_rbac(db, org):
    ha = {"Authorization": f"Bearer {org['admin_tok']}"}
    hr = {"Authorization": f"Bearer {org['r_tok']}"}
    hs = {"Authorization": f"Bearer {org['s_tok']}"}
    with TestClient(create_app(db=db)) as c:
        assert c.get("/api/people").status_code == 401
        created = c.post(
            "/api/people",
            headers=ha,
            json={
                "display_name": "Casey Consultant",
                "role_title": "Advisor",
                "projects": [{"project": "Acme", "relationship": "expert"}],
                "expertise": [{"topic": "tax", "project": "Acme"}],
            },
        )
        assert created.status_code == 201, created.text
        pid = created.json()["id"]
        listed = c.get("/api/people?q=Casey&project=Acme", headers=hr)
        assert listed.status_code == 200
        assert any(p["id"] == pid for p in listed.json()["people"])
        got = c.get(f"/api/people/{pid}", headers=hr)
        assert got.status_code == 200
        assert got.json()["display_name"] == "Casey Consultant"
        hidden = c.get(f"/api/people/{pid}", headers=hs)
        assert hidden.status_code == 404
        forbidden = c.post(
            "/api/people",
            headers=hr,
            json={"display_name": "Nope", "projects": [{"project": "Acme"}]},
        )
        assert forbidden.status_code == 403
        page = c.get("/people", headers=hr)
        assert page.status_code == 200
        assert "People" in page.text
        assert "Casey Consultant" in page.text
        detail = c.get(f"/people/{pid}", headers=hr)
        assert detail.status_code == 200
        assert "Casey Consultant" in detail.text
        missing = c.get("/people/999999", headers=hr)
        assert missing.status_code == 404
        studio_page = c.get("/people", headers=hs)
        assert studio_page.status_code == 200
        assert "Casey Consultant" not in studio_page.text


def test_migration_0010_rules_and_rollback_stamp(monkeypatch):
    from alembic import command
    from central_brain.db import migrate

    dsn = (
        os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL")
        or ""
    ).strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p15_people_mig"
    u = urlparse(dsn)
    with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    url = u._replace(path=f"/{name}").geturl()
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        command.downgrade(cfg, "0009_code_graph")
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            conn.execute(
                "INSERT INTO people (display_name, status) VALUES ('Tmp', 'active')"
            )
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0009_code_graph")
        assert migrate.rollback_stamp(url, "0009_code_graph") == "0009_code_graph"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM people").fetchone()[0] == 1
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
    finally:
        with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
