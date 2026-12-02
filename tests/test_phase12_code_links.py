"""Phase 12.4: memory <-> code links, staleness review, suggestions, code citations in Ask, Code pages."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.db.code_links import code_terms
from central_brain.intelligence.company_qa import company_ask
from central_brain.models import ForbiddenError, ValidationError

FIX = pathlib.Path(__file__).parent / "fixtures" / "graphify"
CTRL_PATH = "SecretsFx/Controllers/AccountController.cs"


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
    db.code_ingest("Acme", "fx", indexed(), actor=admin)
    m1 = db.save("Acme", "architecture", "AccountController uses FxEntities and maps Customer to table tbl_customer; "
                 "login is anonymous.", user=admin)
    m2 = db.save("Studio", "convention", "Studio exports reels at 1080x1920 with captions.", user=admin)
    writer, writer_tok = db.create_user("cl-writer", role="user")
    db.assign_project(writer.id, "Acme", "write")
    reader, reader_tok = db.create_user("cl-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    studio, studio_tok = db.create_user("cl-studio", role="user")
    db.assign_project(studio.id, "Studio", "write")
    ctrl = db.code_search("AccountController", user=admin, kinds=["controller"])["results"][0]["ref"]
    return {"admin": admin, "writer": db.get_user_by_id(writer.id), "writer_tok": writer_tok,
            "reader": db.get_user_by_id(reader.id), "reader_tok": reader_tok, "studio": db.get_user_by_id(studio.id),
            "studio_tok": studio_tok, "m1": m1.id, "m2": m2.id, "ctrl": ctrl, "admin_tok": admin_token}


def test_code_terms():
    t = code_terms("Why does AccountController call FxEntities? see Jwt:Key and tbl_customer, the table and data.")
    assert {"AccountController", "FxEntities", "Jwt:Key", "tbl_customer"} <= set(t)
    assert not {"table", "data", "Why"} & set(t)


def _audit_counts(db) -> tuple[int, int]:
    with db.connect() as conn:
        acts = [x["action"] for x in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'code_graph.%link'")]
    return acts.count("code_graph.link"), acts.count("code_graph.unlink")


def test_link_relink_unlink_and_acl(db, org):
    w, r, s = org["writer"], org["reader"], org["studio"]
    a0 = _audit_counts(db)
    res = db.memory_code_link(org["m1"], org["ctrl"], actor=w)
    assert res["status"] == "linked" and res["entity"]["kind"] == "controller"
    assert db.memory_code_link(org["m1"], org["ctrl"], actor=w)["status"] == "re-verified"
    links = db.memory_code_links(org["m1"], user=r)["links"]
    assert len(links) == 1 and links[0]["stale"] is False and links[0]["relation"] == "mentions"
    with pytest.raises(ForbiddenError):
        db.memory_code_link(org["m1"], org["ctrl"], actor=r)  # read-only on the space
    with pytest.raises(KeyError):
        db.memory_code_link(org["m1"], org["ctrl"], actor=s)  # cannot see the memory at all
    with pytest.raises(KeyError):
        db.memory_code_links(org["m1"], user=s)
    with pytest.raises(KeyError):
        db.memory_code_link(org["m2"], org["ctrl"], actor=org["admin"])  # Studio memory -> Acme code: refused
    with pytest.raises(ValidationError):
        db.memory_code_link(org["m1"], org["ctrl"], actor=w, relation="owns")
    assert db.memory_code_unlink(org["m1"], org["ctrl"], actor=w)["removed"] == 1
    assert db.memory_code_links(org["m1"], user=r)["links"] == []
    a1 = _audit_counts(db)
    assert (a1[0] - a0[0], a1[1] - a0[1]) == (2, 1)


def test_staleness_review_and_reverify(db, org):
    w, admin = org["writer"], org["admin"]
    db.memory_code_link(org["m1"], org["ctrl"], actor=w)
    def content() -> tuple:
        with db.connect() as conn:
            r = conn.execute("SELECT content, updated_at FROM memories WHERE id = %s", (org["m1"],)).fetchone()
        return (r["content"], r["updated_at"])

    before = content()
    p = indexed()
    inc = {**copy.deepcopy(p), "mode": "incremental",
           "entities": [e for e in p["entities"] if e["path"] == CTRL_PATH],
           "edges": [x for x in p["edges"] if x["src"].startswith("gfy:controllers_") or x["src"].startswith("enr:api_endpoint")],
           "communities": [], "file_changes": [{"path": CTRL_PATH, "change": "modified"}]}
    for e in inc["entities"]:
        e["hash"] = "changed-" + e["hash"]
    c = db.code_ingest("Acme", "fx", inc, actor=admin)["counts"]
    assert c["refs_marked_stale"] == 1
    st = db.code_stale_links("Acme", user=org["reader"])
    assert st["total"] == 1 and st["items"][0]["memory_id"] == org["m1"] and st["items"][0]["reason"] == "file changed"
    assert db.memory_code_links(org["m1"], user=w)["links"][0]["stale"] is True
    assert db.code_source_status("Acme", user=w)["sources"][0]["stale_refs"] == 1
    assert db.memory_code_link(org["m1"], org["ctrl"], actor=w)["status"] == "re-verified"
    assert db.code_stale_links("Acme", user=w)["total"] == 0
    assert content() == before  # the memory is never edited
    with pytest.raises(ForbiddenError):
        db.code_stale_links("Acme", user=org["studio"])


def test_suggestions_are_proposals_only(db, org):
    sug = db.code_link_suggest(org["m1"], user=org["reader"])["suggestions"]
    names = {(x["kind"], x["name"]) for x in sug}
    assert {("controller", "AccountController"), ("db_context", "FxEntities"), ("db_table", "tbl_customer")} <= names
    assert db.memory_code_links(org["m1"], user=org["reader"])["links"] == []  # nothing linked automatically
    db.memory_code_link(org["m1"], org["ctrl"], actor=org["writer"])
    assert ("controller", "AccountController") not in {(x["kind"], x["name"]) for x in
                                                       db.code_link_suggest(org["m1"], user=org["reader"])["suggestions"]}
    with pytest.raises(KeyError):
        db.code_link_suggest(org["m1"], user=org["studio"])


def test_ask_cites_code_only_from_readable_spaces(db, org):
    r = company_ask(db, "What does AccountController do with FxEntities?", user=org["reader"])
    kinds = {(x["kind"], x["name"]) for x in r["code"]}
    assert ("controller", "AccountController") in kinds and all(x["ref"].startswith("C-") for x in r["code"])
    s = company_ask(db, "What does AccountController do with FxEntities?", user=org["studio"])
    assert s["code"] == []
    assert company_ask(db, "how are reels exported", user=org["studio"])["code"] == []


def _call(user, fn, **kw):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kw))
    finally:
        reset_current_user(ctx)


def test_mcp_link_tools(db, org):
    from central_brain.tools import code
    from central_brain.tools.runtime import configure

    configure(db=db)
    assert _call(org["writer"], code.memory_code_link, memory_id=org["m1"], entity=org["ctrl"])["status"] == "linked"
    assert len(_call(org["reader"], code.memory_code_links, memory_id=org["m1"])["links"]) == 1
    assert "suggestions" in _call(org["reader"], code.code_link_suggest, memory_id=org["m1"])
    assert _call(org["reader"], code.code_stale_links, space="Acme")["total"] == 0
    assert "error" in _call(org["reader"], code.memory_code_link, memory_id=org["m1"], entity=org["ctrl"])
    assert "error" in _call(org["studio"], code.memory_code_links, memory_id=org["m1"])
    assert _call(org["writer"], code.memory_code_unlink, memory_id=org["m1"], entity=org["ctrl"])["removed"] == 1
    assert rbac.TOOL_PERMISSIONS["memory_code_link"] == rbac.Permission.MEMORY_WRITE
    assert rbac.TOOL_PERMISSIONS["memory_code_unlink"] == rbac.Permission.MEMORY_WRITE


def test_http_links_and_pages(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    hw = {"Authorization": f"Bearer {org['writer_tok']}"}
    hr = {"Authorization": f"Bearer {org['reader_tok']}"}
    hs = {"Authorization": f"Bearer {org['studio_tok']}"}
    m1, ref = org["m1"], org["ctrl"]
    with TestClient(create_app(db=db)) as c:
        assert c.post(f"/api/memories/{m1}/code-links", json={"entity": ref}).status_code == 401
        assert c.post(f"/api/memories/{m1}/code-links", json={"entity": ref}, headers=hr).status_code == 403
        assert c.post(f"/api/memories/{m1}/code-links", json={"entity": ref}, headers=hs).status_code in (403, 404)
        r = c.post(f"/api/memories/{m1}/code-links", json={"entity": ref, "relation": "implements"}, headers=hw)
        assert r.status_code == 201 and r.json()["relation"] == "implements"
        assert c.post(f"/api/memories/{m1}/code-links", content=b"nope", headers=hw).status_code == 400
        assert c.get(f"/api/memories/{m1}/code-links", headers=hr).json()["links"][0]["ref"] == ref
        assert c.get(f"/api/memories/{m1}/code-links", headers=hs).status_code == 404
        assert c.get(f"/api/memories/{m1}/code-suggestions", headers=hr).status_code == 200
        assert c.get("/api/code-graph/Acme/stale-links", headers=hr).json()["total"] == 0
        assert c.get("/api/code-graph/Acme/stale-links", headers=hs).status_code == 403
        assert c.delete(f"/api/memories/{m1}/code-links/{ref}", headers=hw).json()["removed"] == 1
        # pages
        for path in ("/code", "/code?q=Account", "/code/Acme", "/code/Acme?eq=account&authorize=yes",
                     f"/code/entity/{ref}"):
            p = c.get(path, headers=hr)
            assert p.status_code == 200, path
        page = c.get(f"/code/entity/{ref}", headers=hr).text
        assert "AccountController" in page and "Impact" in page and "exposes" in page
        assert "account/profile" in c.get("/code/Acme", headers=hr).text
        assert c.get("/code/Acme", headers=hs).status_code == 403
        assert c.get(f"/code/entity/{ref}", headers=hs).status_code == 404
        leak = c.get("/code?q=AccountController", headers=hs).text
        assert "No matches." in leak and "/code/entity/" not in leak
        f = c.post(f"/code/entity/{ref}/link", data={"memory_id": str(m1), "relation": "mentions"}, headers=hw,
                   follow_redirects=False)
        assert f.status_code == 303 and "linked" in f.headers["location"]
        f2 = c.post(f"/code/entity/{ref}/link", data={"memory_id": "abc"}, headers=hw, follow_redirects=False)
        assert f2.status_code == 303 and "error=" in f2.headers["location"]
        assert f"#{m1}" in c.get(f"/code/entity/{ref}", headers=hr).text


def test_pages_escape_names(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    p = indexed()
    p["entities"].append({"key": "enr:type:Evil", "name": "<script>alert(1)</script>", "kind": "class",
                          "path": "SecretsFx/x.cs", "line": 1})
    db.code_ingest("Acme", "evil", p, actor=org["admin"])
    ref = db.code_search("script", user=org["admin"], space="Acme")["results"][0]["ref"]
    with TestClient(create_app(db=db)) as c:
        h = {"Authorization": f"Bearer {org['reader_tok']}"}
        for path in (f"/code/entity/{ref}", "/code?q=script", "/code/Acme?q=script"):
            body = c.get(path, headers=h).text
            assert "<script>alert(1)</script>" not in body and "&lt;script&gt;" in body, path
