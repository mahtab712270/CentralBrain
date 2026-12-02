"""Phase 14 / 3.10.0: shortest-path lookup and graph view (RBAC like other code_* tools)."""

from __future__ import annotations

import json

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.db.code_graph_read import _hop_label, _path_text
from central_brain.models import ValidationError
from starlette.testclient import TestClient

pytest_plugins = ["tests.test_phase12_code_read"]


def _call(user, fn, **kw):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kw))
    finally:
        reset_current_user(ctx)


def test_hop_labels_match_graphify_style():
    assert _hop_label("uses", "out") == "--uses-->"
    assert _hop_label("references", "in") == "<--references--"
    text = _path_text(
        [{"name": "FastAPI", "ref": "C-1"}, {"name": "ModelField", "ref": "C-2"}],
        ["--uses-->"],
    )
    assert text == "FastAPI --uses--> ModelField"


def test_path_account_controller_to_table(db, org):
    reader = org["reader"]
    res = db.code_path("AccountController", "tbl_customer", user=reader, space="Acme")
    assert res["found"] is True
    assert res["hops"] >= 1
    assert res["hops"] <= res["max_hops"] == 6
    assert res["ms"] < 1000
    assert "AccountController" in res["text"]
    assert "tbl_customer" in res["text"]
    assert "--" in res["text"] and "-->" in res["text"] or "<--" in res["text"]
    assert res["nodes"][0]["name"] == "AccountController"
    assert res["nodes"][-1]["name"] == "tbl_customer"
    assert len(res["edges"]) == res["hops"]
    for e in res["edges"]:
        assert e["label"] in ("--" + e["kind"] + "-->", "<--" + e["kind"] + "--")
        assert e["direction"] in ("forward", "backward")
        assert e["src"].startswith("C-") and e["dst"].startswith("C-")
    assert res["citations"]
    assert any(":" in c for c in res["citations"])
    assert {n["id"] for n in res["graph"]["nodes"]} == {n["ref"] for n in res["nodes"]}

    back = db.code_path("tbl_customer", "AccountController", user=reader, space="Acme")
    assert back["found"] is True
    assert back["hops"] == res["hops"]


def test_path_same_entity_zero_hops(db, org):
    reader = org["reader"]
    hit = db.code_search("AccountController", user=reader, space="Acme", kinds=["controller"])
    ref = hit["results"][0]["ref"]
    res = db.code_path(ref, ref, user=reader, space="Acme")
    assert res["found"] is True
    assert res["hops"] == 0
    assert res["text"] == "AccountController"
    assert res["citations"]


def test_path_fuzzy_and_qualified(db, org):
    reader = org["reader"]
    by_fuzzy = db.code_path("accountcontroller", "tbl_customer", user=reader, space="Acme")
    assert by_fuzzy["found"] is True
    qn = by_fuzzy["from"]["entity"].get("qualified_name")
    assert qn, "resolved entity should include qualified_name"
    by_q = db.code_path(qn, "tbl_customer", user=reader, space="Acme")
    assert by_q["found"] is True
    assert by_q["hops"] == by_fuzzy["hops"]


def test_path_disambiguates_ambiguous_names(db, org):
    reader = org["reader"]
    with db.connect() as conn:
        row = conn.execute(
            "SELECT name FROM code_entities WHERE project = %s AND removed_at IS NULL "
            "GROUP BY name HAVING COUNT(*) > 1 ORDER BY COUNT(*) DESC, name LIMIT 1",
            ("Acme",),
        ).fetchone()
    if not row:
        pytest.skip("fixture has no duplicate entity names")
    name = row["name"]
    res = db.code_path(name, "tbl_customer", user=reader, space="Acme")
    if res["found"]:
        pytest.skip(f"{name!r} resolved uniquely in this fixture")
    assert res["ambiguous"] is True
    cands = res["from"].get("candidates") or []
    assert len(cands) >= 2
    assert all(c.get("name") == name or name.lower() in (c.get("qualified_name") or "").lower() for c in cands)
    picked = db.code_path(cands[0]["ref"], "tbl_customer", user=reader, space="Acme")
    assert picked["from"].get("entity", {}).get("ref") == cands[0]["ref"]


def test_path_max_hops_and_missing(db, org):
    reader = org["reader"]
    full = db.code_path("AccountController", "tbl_customer", user=reader, space="Acme")
    assert full["found"] is True
    if full["hops"] > 1:
        short = db.code_path(
            "AccountController", "tbl_customer", user=reader, space="Acme", max_hops=1,
        )
        if full["hops"] > 1:
            assert short["found"] is False
            assert "no path within 1 hops" in short["reason"]
    missing = db.code_path("AccountController", "NoSuchEntityXYZ", user=reader, space="Acme")
    assert missing["found"] is False
    assert missing["to"]["candidates"] == []
    with pytest.raises(ValidationError):
        db.code_path("A", "B", user=reader, space="Acme", max_hops=99)
    with pytest.raises(ValidationError):
        db.code_path("", "B", user=reader, space="Acme")


def test_path_isolated_by_space(db, org):
    reader = org["reader"]
    studio = org["studio"]
    bot = org["bot"]
    # Studio and the Acme-only bot must not see the Acme path.
    from central_brain.models import ForbiddenError

    with pytest.raises(ForbiddenError):
        db.code_path("AccountController", "tbl_customer", user=studio, space="Acme")
    with pytest.raises(ForbiddenError):
        db.code_path("AccountController", "tbl_customer", user=bot, space="Acme")
    # A Acme name must not resolve through another space the reader can see.
    others = [s for s in db._code_spaces(reader, None) if s != "Acme"]
    if others:
        res = db.code_path("AccountController", "tbl_customer", user=reader, space=others[0])
        assert res["found"] is False


def test_mcp_code_path(db, org):
    from central_brain.tools import code
    from central_brain.tools.runtime import configure

    configure(db=db)
    reader = org["reader"]
    res = _call(reader, code.code_path, space="Acme", start="AccountController", end="tbl_customer")
    assert res["found"] is True
    assert res["citations"]
    bot = org["bot"]
    err = _call(bot, code.code_path, space="Acme", start="AccountController", end="tbl_customer")
    assert "error" in err
    assert "error" in _call(None, code.code_path, space="Acme", start="A", end="B")
    assert rbac.TOOL_PERMISSIONS["code_path"] == rbac.Permission.MEMORY_READ


def test_http_code_path_api_and_rbac(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure

    configure(db=db)
    hr = {"Authorization": f"Bearer {org['reader_tok']}"}
    hs = {"Authorization": f"Bearer {org['studio_tok']}"}
    hb = {"Authorization": f"Bearer {org['bot_tok']}"}
    with TestClient(create_app(db=db)) as c:
        q = "project=Acme&from=AccountController&to=tbl_customer"
        assert c.get(f"/api/code/path?{q}").status_code == 401
        assert c.get(f"/api/code-graph/path?{q}").status_code == 401
        r = c.get(f"/api/code/path?{q}", headers=hr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["found"] is True
        assert body["citations"]
        assert "AccountController" in body["text"]
        r2 = c.get(
            "/api/code-graph/Acme/path?from=AccountController&to=tbl_customer",
            headers=hr,
        )
        assert r2.status_code == 200
        assert r2.json()["hops"] == body["hops"]
        r3 = c.get(
            "/api/code-graph/path?project=Acme&from=AccountController&to=tbl_customer",
            headers=hr,
        )
        assert r3.status_code == 200
        assert c.get("/api/code/path?project=Acme", headers=hr).status_code == 400
        for h in (hs, hb):
            assert c.get(f"/api/code/path?{q}", headers=h).status_code == 403
            assert c.get(
                "/api/code-graph/Acme/path?from=AccountController&to=tbl_customer",
                headers=h,
            ).status_code == 403


def test_code_pages_graph_and_path_form(db, org):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure

    configure(db=db)
    hr = {"Authorization": f"Bearer {org['reader_tok']}"}
    hs = {"Authorization": f"Bearer {org['studio_tok']}"}
    with TestClient(create_app(db=db), follow_redirects=False) as c:
        # Anonymous HTML goes to login.
        anon = c.get("/code/Acme/path")
        assert anon.status_code in (302, 303, 401)
        page = c.get("/code/Acme/path", headers=hr)
        assert page.status_code == 200
        html = page.text
        assert 'name="from"' in html and 'name="to"' in html
        assert "/static/js/vendor/vis-network.min.js" in html
        assert "/static/js/code-graph.js" in html
        assert 'src="/static/js/vendor/vis-network.min.js"' in html
        assert "unpkg.com" not in html and "cdn.jsdelivr.net/npm/vis-network" not in html
        found = c.get(
            "/code/Acme/path?from=AccountController&to=tbl_customer",
            headers=hr,
        )
        assert found.status_code == 200
        assert "id=\"code-graph\"" in found.text
        assert "id=\"code-graph-data\"" in found.text
        assert "AccountController" in found.text
        assert c.get("/code/Acme/path", headers=hs).status_code == 403

        search = c.get(
            "/api/code-graph/search?q=AccountController&kinds=controller",
            headers=hr,
        )
        ref = search.json()["results"][0]["ref"]
        ent = c.get(f"/code/entity/{ref}", headers=hr)
        assert ent.status_code == 200
        assert "id=\"code-graph\"" in ent.text
        assert "/code/Acme/path" in ent.text
        assert "/static/js/code-graph.js" in ent.text

        js = c.get("/static/js/code-graph.js")
        assert js.status_code == 200
        assert "vis-network" in js.text or "vis.Network" in js.text or "vis.DataSet" in js.text
        vendor = c.get("/static/js/vendor/vis-network.min.js")
        assert vendor.status_code == 200
        css = c.get("/static/css/code-graph.css")
        assert css.status_code == 200
