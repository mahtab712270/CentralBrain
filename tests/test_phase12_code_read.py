"""Phase 12.3: code_* MCP tools and read API: golden questions, space ACL (no cross-space leaks), limits."""

from __future__ import annotations

import json
import pathlib

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.models import ValidationError

FIX = pathlib.Path(__file__).parent / "fixtures" / "graphify"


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


def indexed() -> dict:
    return json.loads((FIX / "SecretsFx.indexed.json").read_text("utf-8"))


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.create_project("Studio")
    reader, reader_tok = db.create_user("cr-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    studio, studio_tok = db.create_user("cr-studio", role="user")
    db.assign_project(studio.id, "Studio", "write")
    bot, bot_tok, _space = db.create_bot("cr-bot", owner_user_id=admin.id, actor=admin)
    db.assign_project(bot.id, "Studio", "read")
    db.code_ingest("Acme", "fx", indexed(), actor=admin)
    studio_payload = indexed()
    studio_payload["entities"] = [e for e in studio_payload["entities"] if e["kind"] == "config_key"][:2]
    studio_payload["edges"] = []
    db.code_ingest("Studio", "notes", studio_payload, actor=admin)
    return {"admin": admin, "admin_tok": admin_token, "reader": db.get_user_by_id(reader.id), "reader_tok": reader_tok,
            "studio": db.get_user_by_id(studio.id), "studio_tok": studio_tok, "bot": db.get_user_by_id(bot.id),
            "bot_tok": bot_tok}


def ref_of(db, user, name, kind=None, space="Acme"):
    res = db.code_search(name, user=user, space=space, kinds=[kind] if kind else None)["results"]
    return res[0]["ref"]


def test_golden_questions_top5(db, org):
    r = org["reader"]
    cases = [("AccountController", "controller"), ("account/profile", "api_endpoint"), ("tbl_customer", "db_table"),
             ("Jwt:Key", "config_key"), ("FxEntities", "db_context"), ("IUserService", "interface")]
    for q, kind in cases:
        res = db.code_search(q, user=r)["results"]
        assert kind in [x["kind"] for x in res[:5]], (q, [x["kind"] for x in res[:5]])
    top = db.code_search("AccountController", user=r)["results"][0]
    assert top["kind"] == "controller" and top["ref"].startswith("C-") and top["space"] == "Acme"
    assert "attrs" in top and top["attrs"]["qualified"] == "SecretsFx.Controllers.AccountController"
    with pytest.raises(ValidationError):
        db.code_search("  ", user=r)


def test_entity_neighbours_and_impact(db, org):
    r = org["reader"]
    ctrl = ref_of(db, r, "AccountController", "controller")
    e = db.code_entity_get(ctrl, user=r)
    assert e["out"]["exposes"]["count"] == 2 and e["out"]["injects"]["count"] == 1 and e["out"]["uses"]["count"] == 1
    assert e["memory_links"] == {"total": 0, "stale": 0}
    q = db.code_graph_query(ctrl, user=r, direction="out", edge_kinds=["exposes"], depth=1)
    assert sorted(n["route"] for n in q["nodes"]) == ["Account/Login", "account/profile"]
    q2 = db.code_graph_query(ctrl, user=r, depth=2, limit=5)
    assert len(q2["nodes"]) <= 5 and q2["depth"] == 2
    with pytest.raises(ValidationError):
        db.code_graph_query(ctrl, user=r, direction="sideways")
    # "which endpoints touch table tbl_customer?"
    imp = db.code_impact(ref_of(db, r, "tbl_customer", "db_table"), user=r)
    names = {(x["kind"], x["name"]) for v in imp["affected"].values() for x in v}
    assert ("db_context", "FxEntities") in names and ("controller", "AccountController") in names
    assert imp["summary"].get("api_endpoint") == 2


def test_space_views(db, org):
    r = org["reader"]
    ch = db.code_changes("Acme", user=r)
    assert ch["runs"][0]["changes"] == {"added": 5} and len(ch["runs"][0]["files"]) == 5
    assert db.code_communities("Acme", user=r)["communities"]
    gods = db.code_god_nodes("Acme", user=r)["nodes"]
    assert gods and gods[0]["degree"] >= gods[-1]["degree"]
    eps = db.code_endpoints("Acme", user=r)
    assert eps["total"] == 2
    assert [x["attrs"]["route"] for x in db.code_endpoints("Acme", user=r, authorize=True)["endpoints"]] == ["account/profile"]
    assert db.code_endpoints("Acme", user=r, verb="post")["total"] == 1
    assert db.code_endpoints("Acme", user=r, query="profile")["total"] == 1


def test_no_cross_space_leaks(db, org):
    for who in ("studio", "bot"):
        u = org[who]
        res = db.code_search("AccountController", user=u)
        assert res["results"] == [] and "Acme" not in res["spaces"]
        assert all(x["space"] == "Studio" for x in db.code_search("Jwt", user=u)["results"])
        acme_ref = ref_of(db, org["reader"], "AccountController", "controller")
        with pytest.raises(KeyError) as ei:
            db.code_entity_get(acme_ref, user=u)
        with pytest.raises(KeyError) as missing:
            db.code_entity_get("C-999999999", user=u)
        assert str(ei.value) == str(missing.value)  # forbidden looks exactly like missing
        for fn in (db.code_graph_query, db.code_impact):
            with pytest.raises(KeyError):
                fn(acme_ref, user=u)
        for fn in (db.code_changes, db.code_communities, db.code_god_nodes, db.code_endpoints, db.code_source_status):
            with pytest.raises(Exception) as exc:
                fn("Acme", user=u)
            assert type(exc.value).__name__ == "ForbiddenError"
    # the reader never sees Studio either
    assert all(x["space"] == "Acme" for x in db.code_search("Jwt", user=org["reader"])["results"])


def _call(user, fn, **kw):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kw))
    finally:
        reset_current_user(ctx)


def test_mcp_tools(db, org):
    from central_brain.tools import code
    from central_brain.tools.runtime import configure

    configure(db=db)
    r = org["reader"]
    res = _call(r, code.code_search, query="AccountController", kinds="controller")
    ref = res["results"][0]["ref"]
    assert _call(r, code.code_entity_get, entity=ref)["entity"]["kind"] == "controller"
    assert _call(r, code.code_graph_query, entity=ref, direction="out")["nodes"]
    assert _call(r, code.code_impact, entity=ref)["entity"]["ref"] == ref
    assert _call(r, code.code_changes, space="Acme")["runs"]
    assert _call(r, code.code_source_status, space="Acme")["sources"][0]["name"] == "fx"
    assert "communities" in _call(r, code.code_communities, space="Acme")
    assert _call(r, code.code_god_nodes, space="Acme")["nodes"]
    assert _call(r, code.code_endpoints, space="Acme", authorize="no")["total"] == 1
    assert _call(r, code.code_endpoints, space="Acme", filter_attr="Nope")["total"] == 0
    b = org["bot"]
    assert _call(b, code.code_search, query="AccountController")["results"] == []
    assert "error" in _call(b, code.code_entity_get, entity=ref)
    assert "error" in _call(b, code.code_endpoints, space="Acme")
    assert "error" in _call(None, code.code_search, query="x")
    for name in ("code_search", "code_entity_get", "code_graph_query", "code_impact", "code_changes",
                 "code_source_status", "code_communities", "code_god_nodes", "code_endpoints"):
        assert rbac.TOOL_PERMISSIONS[name] == rbac.Permission.MEMORY_READ


def test_http_read_api(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    hr = {"Authorization": f"Bearer {org['reader_tok']}"}
    hs = {"Authorization": f"Bearer {org['studio_tok']}"}
    hb = {"Authorization": f"Bearer {org['bot_tok']}"}
    with TestClient(create_app(db=db)) as c:
        assert c.get("/api/code-graph/search?q=Account").status_code == 401
        r = c.get("/api/code-graph/search?q=AccountController&kinds=controller", headers=hr)
        assert r.status_code == 200
        ref = r.json()["results"][0]["ref"]
        assert c.get("/api/code-graph/search?q=", headers=hr).status_code == 400
        assert c.get(f"/api/code-graph/entity/{ref}", headers=hr).json()["entity"]["ref"] == ref
        assert c.get(f"/api/code-graph/entity/{ref}/neighbors?direction=out&depth=2", headers=hr).status_code == 200
        assert c.get(f"/api/code-graph/entity/{ref}/impact", headers=hr).status_code == 200
        assert c.get("/api/code-graph/entity/nonsense", headers=hr).status_code == 400
        for path in ("changes", "communities", "god-nodes", "endpoints?authorize=yes", "search?q=Login"):
            assert c.get(f"/api/code-graph/Acme/{path}", headers=hr).status_code == 200, path
        for h in (hs, hb):
            assert c.get(f"/api/code-graph/entity/{ref}", headers=h).status_code == 404
            assert c.get(f"/api/code-graph/entity/{ref}/impact", headers=h).status_code == 404
            assert c.get("/api/code-graph/Acme/endpoints", headers=h).status_code == 403
            assert c.get("/api/code-graph/search?q=AccountController", headers=h).json()["results"] == []
        for path in ("search?q=x", "entity/C-1", "Acme/changes", "Acme/endpoints"):
            assert c.get(f"/api/code-graph/{path}").status_code == 401, path
