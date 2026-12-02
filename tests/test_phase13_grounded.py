"""Phase 13.2: grounded Known / Evidence / Unknown answers."""

from __future__ import annotations

import pytest
from central_brain.intelligence import grounded
from central_brain.intelligence.company_qa import company_ask


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.create_project("Studio")
    m1 = db.save("Acme", "architecture", "Acme uses Entity Framework 6 for data access in the MVC application.",
                 user=admin)
    m2 = db.save("Acme", "workflow", "Acme releases go to IIS every Thursday evening after QA sign-off.", user=admin)
    m3 = db.save("Studio", "convention", "Studio exports reels at 1080x1920 with burned-in captions.", user=admin)
    reader, _ = db.create_user("g-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    outsider, _ = db.create_user("g-outsider", role="user")
    return {"admin": admin, "reader": db.get_user_by_id(reader.id), "outsider": db.get_user_by_id(outsider.id),
            "m1": m1, "m2": m2, "m3": m3}


def test_build_known_requires_resolvable_citation(db, org):
    g = grounded.build(db, "Which ORM does Acme use?", answers=[org["m1"]],
                       claims=[("Acme uses EF6.", [f"M-{org['m1'].id}"]), ("It also uses Dapper.", ["M-999999"]),
                               ("Uncited claim here.", [])])
    assert g["format"] == grounded.FORMAT
    assert [k["cites"] for k in g["known"]] == [[f"M-{org['m1'].id}"]]
    assert "It also uses Dapper." in g["unsupported"] and "Uncited claim here." in g["unsupported"]
    assert any("Not established" in u for u in g["unknown"])
    assert g["evidence"][0]["id"] == f"M-{org['m1'].id}" and g["evidence"][0]["kind"] == "memory"


def test_build_abstained_has_no_known(db, org):
    g = grounded.build(db, "Which Kafka topics?", leads=[org["m2"]], abstained=True)
    assert g["known"] == [] and g["confidence"] == "none"
    assert g["evidence"] and all(e.get("weak") for e in g["evidence"])
    assert g["unknown"][0].startswith("Nothing you can see answers")


def test_unknown_lists_terms_the_sources_do_not_mention(db, org):
    g = grounded.build(db, "Does Acme use Entity Framework with Redis caching?", answers=[org["m1"]])
    joined = " ".join(g["unknown"]).lower()
    assert "redis" in joined and "entity" not in joined


def test_code_and_module_evidence(db, org):
    g = grounded.build(db, "q", answers=[org["m1"]], code=[{"ref": "C-5", "name": "AccountController",
                                                            "kind": "controller", "space": "Acme"}],
                       modules=[{"id": 7, "name": "Auth pack", "description": "Login module", "project": "Acme"}],
                       claims=[("Module claim", ["MOD-7"]), ("Code claim", ["C-5"])])
    ids = {e["id"] for e in g["evidence"]}
    assert {"C-5", "MOD-7", f"M-{org['m1'].id}"} <= ids
    assert len(g["known"]) == 2


def test_uncited_sentences():
    ans = ("1) Known — Acme uses EF6 for all data access [M-1]. It runs on IIS behind a load balancer.\n"
           "2) How it works / layout — path=x\n4) Unknown — none")
    out = grounded.uncited_sentences(ans, section="Known")
    assert out == ["It runs on IIS behind a load balancer."]


def test_company_ask_carries_structure(db, org):
    res = company_ask(db, "Which ORM does Acme use for data access?", user=org["admin"])
    if res["status"] == "answered":
        st = res["answer_structure"]
        ev = {e["id"] for e in st["evidence"]}
        assert st["known"] and all(set(k["cites"]) <= ev for k in st["known"])
    else:
        assert res["answer_structure"]["known"] == []


def test_company_ask_structure_respects_acl(db, org):
    res = company_ask(db, "How are Studio reels exported?", user=org["reader"])
    st = res.get("answer_structure") or {}
    assert all(e.get("space") != "Studio" for e in st.get("evidence", []))
    res2 = company_ask(db, "Which ORM does Acme use?", user=org["outsider"])
    assert res2["status"] == "dont_know" and not res2.get("answer_structure", {}).get("known")


def test_flag_off(db, org, monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_GROUNDED", "off")
    res = company_ask(db, "Which ORM does Acme use for data access?", user=org["admin"])
    assert "answer_structure" not in res


def test_eval_reports_grounded_metrics(db, org):
    from central_brain.intelligence.eval_lab import run_eval, save_question

    save_question(db, "Acme", "Which ORM does Acme use for data access?", expected_memory_ids=[org["m1"].id],
                  user=org["admin"])
    save_question(db, "Acme", "Which Kafka topics does Acme publish?", expect_unknown=True, user=org["admin"])
    m = run_eval(db, "Acme", user=org["admin"], persist=False)["metrics"]
    assert {"claim_support", "unsupported_claim_rate", "idk_known_leak"} <= set(m)
    assert m["unsupported_claim_rate"] == 0.0 and m["idk_known_leak"] == 0.0
