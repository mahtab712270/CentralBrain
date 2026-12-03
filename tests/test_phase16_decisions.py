"""Wave B 4.1.0: decision log (unit, API, MCP, RBAC, company_ask, migration)."""

from __future__ import annotations

import json
import os
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.intelligence.company_qa import DONT_KNOW, company_ask
from central_brain.models import ForbiddenError, ValidationError
from central_brain.server import create_app
from central_brain.tools import decisions as decision_tools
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
    mem = db.save(
        "Acme",
        "decision",
        "Acme chose bKash as the only mobile wallet for refunds.",
        user=admin,
    )
    writer, w_tok = db.create_user("d-writer", role="user", display_name="Dana Writer")
    db.assign_project(writer.id, "Acme", "write")
    reader, r_tok = db.create_user("d-reader", role="user", display_name="Riley Reader")
    db.assign_project(reader.id, "Acme", "read")
    studio, s_tok = db.create_user("s-user", role="user", display_name="Sam Studio")
    db.assign_project(studio.id, "Studio", "admin")
    return {
        "admin": admin,
        "admin_tok": admin_token,
        "writer": db.get_user_by_id(writer.id),
        "w_tok": w_tok,
        "reader": db.get_user_by_id(reader.id),
        "r_tok": r_tok,
        "studio": db.get_user_by_id(studio.id),
        "s_tok": s_tok,
        "mem": mem,
    }


def test_writer_creates_and_reader_sees(db, org):
    rec = db.save_decision(
        org["writer"],
        project="Acme",
        title="bKash is the only refund wallet",
        decided_on="2026-01-15",
        rationale="Single wallet reduces support load.",
        status="accepted",
        citations=[{"kind": "memory", "ref": str(org["mem"].id), "quote": "bKash only"}],
    )
    assert rec["project"] == "Acme"
    assert rec["status"] == "accepted"
    assert rec["decided_on"] == "2026-01-15"
    assert rec["citations"][0]["kind"] == "memory"
    assert rec["citations"][0]["ref"] == str(org["mem"].id)
    got = db.get_decision(rec["id"], user=org["reader"])
    assert got["title"] == rec["title"]
    listed = db.list_decisions(org["reader"], project="Acme", q="bKash")
    assert any(r["id"] == rec["id"] for r in listed)


def test_space_isolation_and_explicit_project(db, org):
    rec = db.save_decision(
        org["admin"],
        project="Acme",
        title="Acme-only decision",
        status="accepted",
        rationale="Not for Studio.",
    )
    with pytest.raises(KeyError):
        db.get_decision(rec["id"], user=org["studio"])
    with pytest.raises(ForbiddenError):
        db.list_decisions(org["studio"], project="Acme")
    studio_rows = db.list_decisions(org["studio"])
    assert all(r["project"] != "Acme" for r in studio_rows)
    assert all(r["id"] != rec["id"] for r in studio_rows)
    with pytest.raises(ForbiddenError):
        db.save_decision(
            org["studio"],
            project="Acme",
            title="Nope",
            status="proposed",
        )
    with pytest.raises(ForbiddenError):
        db.save_decision(
            org["reader"],
            project="Acme",
            title="Reader cannot write",
            status="proposed",
        )


def test_citation_stripping_and_validation(db, org):
    rec = db.save_decision(
        org["admin"],
        project="Acme",
        title="Wallet",
        status="accepted",
        citations=[
            {"kind": "memory", "ref": str(org["mem"].id), "quote": "bKash"},
            {"kind": "url", "ref": "https://example.invalid/policy", "quote": ""},
        ],
    )
    # Studio user cannot see the decision at all (hidden space → not found)
    with pytest.raises(KeyError):
        db.get_decision(rec["id"], user=org["studio"])
    # Reader in Acme sees both citations (url is not space-gated; memory is Acme)
    got = db.get_decision(rec["id"], user=org["reader"])
    kinds = {c["kind"] for c in got["citations"]}
    assert kinds == {"memory", "url"}
    with pytest.raises(ValidationError):
        db.save_decision(org["admin"], project="Acme", title="")
    with pytest.raises(ValidationError):
        db.save_decision(
            org["admin"], project="Acme", title="x", status="nope"
        )
    with pytest.raises(ValidationError):
        db.save_decision(
            org["admin"],
            project="Acme",
            title="x",
            decided_on="15/01/2026",
        )


def test_supersede_marks_previous(db, org):
    first = db.save_decision(
        org["admin"],
        project="Acme",
        title="Old wallet rule",
        status="accepted",
        decided_on="2025-01-01",
    )
    second = db.save_decision(
        org["admin"],
        project="Acme",
        title="New wallet rule",
        status="accepted",
        decided_on="2026-01-15",
        supersedes_id=first["id"],
    )
    old = db.get_decision(first["id"], user=org["admin"])
    assert old["status"] == "superseded"
    assert second["supersedes_id"] == first["id"]


def test_company_ask_cites_decisions_without_changing_idk(db, org):
    rec = db.save_decision(
        org["admin"],
        project="Acme",
        title="bKash is the only refund wallet",
        rationale="Acme chose bKash as the only mobile wallet for refunds.",
        status="accepted",
        citations=[{"kind": "memory", "ref": str(org["mem"].id)}],
    )
    # Existing memory answer still works; related decisions are attached.
    r = company_ask(db, "What is the only mobile wallet for Acme refunds?", user=org["admin"])
    assert r["status"] == "answered"
    assert r["sources"][0]["memory_id"] == org["mem"].id
    assert any(d["decision_id"] == rec["id"] for d in r.get("decisions") or [])
    # Hidden from Studio, and IDK text is unchanged for an out-of-scope question.
    r2 = company_ask(db, "What is the only mobile wallet for Acme refunds?", user=org["studio"])
    assert r2["status"] == "dont_know" and r2["answer"] == DONT_KNOW
    assert not any(d.get("space") == "Acme" for d in r2.get("decisions") or [])
    nothing = company_ask(
        db, "What is the airspeed velocity of an unladen swallow?", user=org["admin"]
    )
    assert nothing["status"] == "dont_know" and nothing["answer"] == DONT_KNOW
    assert nothing["sources"] == []


def test_mcp_and_http_rbac(db, org):
    rec = db.save_decision(
        org["admin"],
        project="Acme",
        title="API visible decision",
        status="accepted",
        rationale="For the HTTP test.",
    )
    listed = _call(org["reader"], decision_tools.decisions_search, project="Acme", q="API visible")
    payload = listed.get("data", listed)
    people = payload.get("decisions") if isinstance(payload, dict) else None
    if people is None and "decisions" in listed:
        people = listed["decisions"]
    assert people is not None
    assert any(d["id"] == rec["id"] for d in people)
    hidden = _call(org["studio"], decision_tools.decisions_get, decision_id=rec["id"])
    assert "API visible decision" not in json.dumps(hidden)
    denied = _call(
        org["reader"],
        decision_tools.decisions_save,
        project="Acme",
        title="No write",
    )
    assert "error" in denied or denied.get("ok") is False

    ha = {"Authorization": f"Bearer {org['admin_tok']}"}
    hr = {"Authorization": f"Bearer {org['r_tok']}"}
    hs = {"Authorization": f"Bearer {org['s_tok']}"}
    with TestClient(create_app(db=db)) as c:
        assert c.get("/api/decisions").status_code == 401
        created = c.post(
            "/api/decisions",
            headers=ha,
            json={
                "project": "Acme",
                "title": "HTTP decision",
                "status": "accepted",
                "decided_on": "2026-02-01",
                "rationale": "Posted via API.",
            },
        )
        assert created.status_code == 201, created.text
        pid = created.json()["id"]
        assert c.get("/api/decisions?project=Acme&q=HTTP", headers=hr).status_code == 200
        assert c.get(f"/api/decisions/{pid}", headers=hr).status_code == 200
        assert c.get(f"/api/decisions/{pid}", headers=hs).status_code == 404
        assert c.get("/api/decisions?project=Acme", headers=hs).status_code == 403
        page = c.get("/decisions", headers=hr)
        assert page.status_code == 200 and "HTTP decision" in page.text
        studio_page = c.get("/decisions", headers=hs)
        assert studio_page.status_code == 200 and "HTTP decision" not in studio_page.text
        assert c.get("/decisions", headers=hr).text  # nav is on the page
        forbidden = c.post(
            "/api/decisions",
            headers=hr,
            json={"project": "Acme", "title": "Nope", "status": "proposed"},
        )
        assert forbidden.status_code == 403


def test_migration_0011_rules_and_rollback_stamp(monkeypatch):
    from alembic import command
    from central_brain.db import migrate

    dsn = (
        os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL")
        or ""
    ).strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p16_decisions_mig"
    u = urlparse(dsn)
    with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    url = u._replace(path=f"/{name}").geturl()
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        command.downgrade(cfg, "0010_people")
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            conn.execute(
                "INSERT INTO decisions (project, title, status) VALUES ('P', 'T', 'proposed')"
            )
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0010_people")
        assert migrate.rollback_stamp(url, "0010_people") == "0010_people"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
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
