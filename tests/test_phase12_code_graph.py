"""Phase 12.1: code-graph schema and ingest (structure only), space ACL, staleness, migration rules."""

from __future__ import annotations

import copy
import json
import os
import pathlib
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain import rbac
from central_brain.db.code_graph import PAYLOAD_FORMAT, validate_payload
from central_brain.models import ForbiddenError, ValidationError

FIX = pathlib.Path(__file__).parent / "fixtures" / "graphify"
DUMMY_SECRETS = ("G0DummyPass", "G0WebCfgPass", "G0SMS-TOKEN", "G0ENVSECRET", "G0INLINEKEY", "G0CONSTSECRET",
                 "G0DUMMYJWTKEY", "G0DUMMY-SMTP-KEY")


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


def golden() -> dict:
    return json.loads((FIX / "SecretsFx.payload.json").read_text(encoding="utf-8"))


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.create_project("Studio")
    writer, writer_tok = db.create_user("c-writer", role="user")
    db.assign_project(writer.id, "Acme", "write")
    reader, reader_tok = db.create_user("c-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    studio, studio_tok = db.create_user("c-studio", role="user")
    db.assign_project(studio.id, "Studio", "write")
    return {"admin": admin, "admin_tok": admin_token, "writer": db.get_user_by_id(writer.id), "writer_tok": writer_tok,
            "reader": db.get_user_by_id(reader.id), "reader_tok": reader_tok,
            "studio": db.get_user_by_id(studio.id), "studio_tok": studio_tok}


def test_golden_payload_has_no_values_or_secrets():
    raw = (FIX / "SecretsFx.payload.json").read_text(encoding="utf-8")
    assert not any(s in raw for s in DUMMY_SECRETS)
    graph = (FIX / "SecretsFx.graph.json").read_text(encoding="utf-8")
    assert not any(s in graph for s in DUMMY_SECRETS)  # Graphify code-only never carries literals or config values
    p = golden()
    assert p["format"] == PAYLOAD_FORMAT
    keys = {e["name"] for e in p["entities"] if e["kind"] == "config_key"}
    assert {"Jwt:Key", "appSettings:SmsGatewayToken", "connectionStrings:LiveEntities", "PAYMENT_SECRET"} <= keys


def test_ingest_full_then_idempotent(db, org):
    res = db.code_ingest("Acme", "secretsfx", golden(), actor=org["writer"])
    c = res["counts"]
    assert c["entities"] == len(golden()["entities"]) and c["entities_added"] == c["entities"] and c["edges"] > 30
    st = db.code_source_status("Acme", user=org["reader"])
    src = st["sources"][0]
    assert src["entity_total"] == c["entities"] and src["entities"]["api_endpoint"] == 2 and src["edges"] == c["edges"]
    again = db.code_ingest("Acme", "secretsfx", golden(), actor=org["writer"])["counts"]
    assert again["entities_added"] == 0 and again["entities_removed"] == 0 and again["entities_changed"] == 0
    assert db.code_source_status("Acme", user=org["reader"])["sources"][0]["entity_total"] == c["entities"]
    with db.connect() as conn:
        ep = conn.execute("SELECT attrs FROM code_entities WHERE kind = 'api_endpoint' AND name LIKE 'GET %%'").fetchone()
        assert ep["attrs"]["authorize"] is True and ep["attrs"]["route"] == "account/profile"
        blob = json.dumps([dict(r) for r in conn.execute("SELECT name, signature, attrs, path FROM code_entities")],
                          default=str)
    assert not any(s in blob for s in DUMMY_SECRETS)


def test_full_and_incremental_removal(db, org):
    p = golden()
    db.code_ingest("Acme", "fx", p, actor=org["writer"])
    full = copy.deepcopy(p)
    full["entities"] = [e for e in full["entities"] if "Profile" not in e["name"] and "profile" not in e["key"].lower()]
    full["snapshot_id"] = "fx-0002"
    c = db.code_ingest("Acme", "fx", full, actor=org["writer"])["counts"]
    assert c["entities_removed"] >= 1
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) n FROM code_entities WHERE name = 'AccountController.Profile()' "
                            "AND removed_at IS NOT NULL").fetchone()["n"] == 1
    # incremental: only the touched file is reconciled; other files are untouched
    inc = {"format": PAYLOAD_FORMAT, "mode": "incremental", "snapshot_id": "fx-0003",
           "entities": [e for e in p["entities"] if e["path"].endswith("FxEntities.cs") and e["name"] != "Email"],
           "edges": [], "file_changes": [{"path": "SecretsFx/Data/FxEntities.cs", "change": "modified",
                                          "old_hash": "a", "new_hash": "b"}]}
    c = db.code_ingest("Acme", "fx", inc, actor=org["writer"])["counts"]
    assert c["entities_removed"] == 1 and c["file_changes"] == 1
    st = db.code_source_status("Acme", user=org["writer"])["sources"][0]
    assert st["entities"]["controller"] == 1 and st["runs"][0]["mode"] == "incremental"
    # a removed entity comes back when seen again
    c = db.code_ingest("Acme", "fx", p, actor=org["writer"])["counts"]
    assert c["entities_added"] >= 2


def test_value_fields_and_secret_labels_are_refused(db, org):
    bad = golden()
    bad["entities"][0]["attrs"] = {"value": "Server=x;Password=y"}
    with pytest.raises(ValidationError, match="not allowed"):
        db.code_ingest("Acme", "fx", bad, actor=org["writer"])
    bad = golden()
    bad["entities"][0]["value"] = "x"
    with pytest.raises(ValidationError, match="structure only"):
        validate_payload(bad)
    with pytest.raises(ValidationError, match="format"):
        validate_payload({"entities": []})
    sec = golden()
    sec["entities"].append({"key": "enr:config_key:Leak", "name": "AKIAIOSFODNN7EXAMPLE", "kind": "config_key"})
    sec["entities"].append({"key": "enr:x:mail", "name": "notes for karim.x@example.org", "kind": "file",
                            "path": "docs/karim.x@example.org.md"})
    sec["entities"].append({"key": "enr:x:kind", "name": "x", "kind": "spaceship"})
    c = db.code_ingest("Acme", "fx", sec, actor=org["writer"])["counts"]
    assert c["rejected_secret"] == 1 and c["rejected_bad_kind"] == 1 and c["rejected_pii_redacted"] >= 1
    with db.connect() as conn:
        blob = json.dumps([dict(r) for r in conn.execute("SELECT name, path FROM code_entities")], default=str)
    assert "AKIAIOSFODNN7EXAMPLE" not in blob and "karim.x@example.org" not in blob


def test_space_acl(db, org):
    with pytest.raises(ForbiddenError):
        db.code_ingest("Acme", "fx", golden(), actor=org["reader"])  # read-only on Acme
    with pytest.raises(ForbiddenError):
        db.code_ingest("Acme", "fx", golden(), actor=org["studio"])  # other space
    db.code_ingest("Acme", "fx", golden(), actor=org["writer"])
    with pytest.raises(ForbiddenError):
        db.code_source_status("Acme", user=org["studio"])
    assert db.code_source_status("Studio", user=org["studio"])["sources"] == []
    with pytest.raises(ValidationError):
        db.code_ingest("Acme", "bad name!", golden(), actor=org["writer"])


def test_staleness_marks_refs_never_edits_memories(db, org):
    db.code_ingest("Acme", "fx", golden(), actor=org["writer"])
    m = db.save("Acme", "architecture", "AccountController.Login handles sign-in with an anonymous POST.",
                user=org["admin"])
    with db.connect() as conn:
        eid = conn.execute("SELECT id FROM code_entities WHERE name = 'AccountController.Login()'").fetchone()["id"]
        conn.execute("INSERT INTO memory_code_refs (memory_id, entity_id, relation) VALUES (%s, %s, 'mentions')",
                     (m.id, eid))
    inc = {"format": PAYLOAD_FORMAT, "mode": "incremental", "snapshot_id": "fx-9",
           "entities": [e for e in golden()["entities"] if e["path"].endswith("AccountController.cs")],
           "file_changes": [{"path": "SecretsFx/Controllers/AccountController.cs", "change": "modified"}]}
    c = db.code_ingest("Acme", "fx", inc, actor=org["writer"])["counts"]
    assert c["refs_marked_stale"] == 1
    with db.connect() as conn:
        r = conn.execute("SELECT stale, stale_reason FROM memory_code_refs").fetchone()
    assert r["stale"] and r["stale_reason"] == "file changed"
    assert db.get(m.id).content.startswith("AccountController.Login")
    assert db.code_source_status("Acme", user=org["reader"])["sources"][0]["stale_refs"] == 1


def test_bot_needs_write_on_its_space(db, org):
    bot, _tok, _space = db.create_bot("c-bot", owner_user_id=org["admin"].id, actor=org["admin"])
    db.assign_project(bot.id, "Studio", "write")
    bot = db.get_user_by_id(bot.id)
    db.code_ingest("Studio", "studio-code", golden(), actor=bot)
    with pytest.raises(ForbiddenError):
        db.code_ingest("Acme", "fx", golden(), actor=bot)


def test_http_ingest_and_status(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    body = json.dumps(golden())
    with TestClient(create_app(db=db)) as client:
        hw = {"Authorization": f"Bearer {org['writer_tok']}", "Content-Type": "application/json"}
        hr = {"Authorization": f"Bearer {org['reader_tok']}", "Content-Type": "application/json"}
        hs = {"Authorization": f"Bearer {org['studio_tok']}"}
        assert client.post("/api/code-graph/Acme/ingest?source=fx", content=body).status_code == 401
        assert client.post("/api/code-graph/Acme/ingest?source=fx", content=body, headers=hr).status_code == 403
        r = client.post("/api/code-graph/Acme/ingest?source=fx", content=body, headers=hw)
        assert r.status_code == 201 and r.json()["counts"]["entities"] > 40
        assert client.post("/api/code-graph/Acme/ingest?source=fx", content=b"{", headers=hw).status_code == 400
        bad = golden()
        bad["entities"][0]["attrs"] = {"body": "x"}
        assert client.post("/api/code-graph/Acme/ingest?source=fx", content=json.dumps(bad), headers=hw).status_code == 400
        s = client.get("/api/code-graph/Acme/status", headers=hr)
        assert s.status_code == 200 and s.json()["sources"][0]["name"] == "fx"
        assert client.get("/api/code-graph/Acme/status", headers=hs).status_code == 403


def test_cli_ingest_file(db, org, tmp_path, monkeypatch):
    from central_brain.code_graph import ingest_file

    f = tmp_path / "p.json"
    f.write_text(json.dumps(golden()), encoding="utf-8")
    monkeypatch.setattr(ingest_file, "Database", lambda bootstrap=False: db)
    assert ingest_file.main([str(f), "--space", "Acme", "--source", "cli-src", "--actor", "c-writer"]) == 0
    assert db.code_source_status("Acme", user=org["writer"])["sources"][0]["name"] == "cli-src"


def test_migration_0009_rules_and_rollback_stamp(monkeypatch):
    from alembic import command
    from central_brain.db import migrate

    dsn = (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p121_mig"
    u = urlparse(dsn)
    with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    url = u._replace(path=f"/{name}").geturl()
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        command.downgrade(cfg, "0008_clients")
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            conn.execute("INSERT INTO code_sources (project, name) VALUES ('P', 's')")
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0008_clients")
        assert migrate.rollback_stamp(url, "0008_clients") == "0008_clients"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM code_sources").fetchone()[0] == 1
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
    finally:
        with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()", (name,))
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
