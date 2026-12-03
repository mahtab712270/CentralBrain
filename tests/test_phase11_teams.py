"""Phase 11.1: teams, team grants, spaces, promote, Teams UI, migration 0004.

Leak tests: a content bot must never see another bot's private space, team-dev
or Acme through any read path (keyword, semantic, hybrid, context, search
engine, datatable, graph, drafts, project list), and a dev bot must never see
team-content.
"""

from __future__ import annotations

import json
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.db.teams import private_space_name, teams_enabled
from central_brain.models import ForbiddenError, ValidationError
from central_brain.server import create_app
from central_brain.tools import memory as memory_tools
from central_brain.tools.runtime import configure
from starlette.testclient import TestClient

M_DEV = "ZQDEVONLY kubernetes deploy runbook marker"
M_CONTENT = "ZQCONTENTONLY caption style marker for reels"
M_ACME = "ZQACMEONLY client invoice database marker"
M_STUDIO = "ZQSTUDIOSHARED brand voice marker is friendly"
M_PRIV_A = "ZQPRIVATEA neutral6 posted yesterday about tea marker"
M_PRIV_B = "ZQPRIVATEB hanti draft idea marker"
ALL = {"dev": M_DEV, "content": M_CONTENT, "acme": M_ACME, "studio": M_STUDIO,
       "priv_a": M_PRIV_A, "priv_b": M_PRIV_B}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("CENTRALBRAIN_TEAMS", "on")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("MEMORY_AUTO_ENRICH", "false")
    monkeypatch.setenv("MEMORY_AUTO_REASON_ON_SEARCH", "false")
    monkeypatch.setenv("MEMORY_AI_QUERY_REWRITE", "false")
    monkeypatch.setenv("MEMORY_AI_CONTEXT_COMPRESS", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    rbac.reset_denial_cache()
    yield
    rbac.reset_denial_cache()


def _call(user, fn, **kwargs):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kwargs))
    finally:
        reset_current_user(ctx)


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    out = db.seed_default_spaces(actor=admin)
    assert set(out["teams"]) == {"owners", "content", "dev", "coordination"}
    lead, lead_tok = db.create_user("p11-content-lead", role="user")
    human, human_tok = db.create_user("p11-human", role="user")
    neutral, neutral_tok = db.create_user("p11-neutral6", role="service")
    hanti, hanti_tok = db.create_user("p11-hanti", role="service")
    qa, qa_tok = db.create_user("p11-qa", role="service")
    father, father_tok = db.create_user("p11-father", role="service")
    db.add_team_member("content", lead.id, "lead")
    db.add_team_member("content", neutral.id)
    db.add_team_member("content", hanti.id)
    db.add_team_member("dev", qa.id)
    db.add_team_member("coordination", father.id)
    pa = db.ensure_private_space(neutral.id, lead.id)
    pb = db.ensure_private_space(hanti.id, lead.id)
    db.save("team-dev", "decision", M_DEV, user=admin)
    db.save("team-content", "decision", M_CONTENT, user=admin)
    db.save("Acme", "decision", M_ACME, user=admin)
    db.save("Studio", "decision", M_STUDIO, user=admin)
    db.save(pa, "decision", M_PRIV_A, user=admin)
    db.save(pb, "decision", M_PRIV_B, user=admin)
    return {
        "admin": admin, "admin_tok": admin_token, "lead": lead, "lead_tok": lead_tok,
        "human": human, "human_tok": human_tok, "neutral": neutral, "neutral_tok": neutral_tok,
        "hanti": hanti, "hanti_tok": hanti_tok, "qa": qa, "qa_tok": qa_tok,
        "father": father, "father_tok": father_tok, "pa": pa, "pb": pb,
    }


@pytest.fixture()
def client(db):
    configure(db=db)
    with TestClient(create_app(db=db)) as c:
        yield c


def _h(tok):
    return {"Authorization": f"Bearer {tok}"}


# --- model / effective scope ---------------------------------------------------


def test_flag_default_off(monkeypatch):
    monkeypatch.delenv("CENTRALBRAIN_TEAMS", raising=False)
    assert teams_enabled() is False


def test_seed_layout_and_idempotent(db, org):
    grants = {(g["team"], g["project"]): (g["scope"], g["lead_scope"]) for g in db.list_team_grants()}
    assert grants[("content", "Studio")] == ("read", "write")
    assert grants[("content", "team-content")] == ("write", "admin")
    assert grants[("coordination", "team-dev")] == ("read", None)
    assert grants[("coordination", "Acme")] == ("read", None)
    assert ("content", "Acme") not in grants
    assert db.get_project_by_name("Studio").kind == "shared"
    assert db.get_project_by_name("team-dev").kind == "team"
    assert db.get_project_by_name(org["pa"]).kind == "private"
    again = db.seed_default_spaces(actor=org["admin"])
    assert again == {"teams": [], "spaces": [], "grants": 0}


def test_effective_scope_is_max_and_bots_capped(db, org):
    n, lead = org["neutral"], org["lead"]
    assert db.project_scope(n, "team-content") == "write"
    assert db.project_scope(n, "Studio") == "read"
    assert db.project_scope(lead, "team-content") == "admin"   # lead_scope
    assert db.project_scope(lead, "Studio") == "write"
    # bot capped at Editor even when a team grants Project admin
    db.set_team_grant("content", "team-content", "admin")
    assert db.project_scope(n, "team-content") == "write"
    # a direct grant higher than the team grant wins (max), never lowered by teams
    db.assign_project(org["human"].id, "Studio", "write")
    db.add_team_member("content", org["human"].id)
    assert db.project_scope(org["human"], "Studio") == "write"
    assert db.effective_project_scopes(n)[org["pa"]] == "write"
    assert db.project_scope(n, "team-dev") is None
    assert db.project_scope(n, "Acme") is None


def test_flag_off_team_grants_give_nothing(db, org, monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_TEAMS", "off")
    n = org["neutral"]
    assert db.project_scope(n, "team-content") is None
    assert db.project_scope(n, "Studio") is None
    # private spaces are direct memberships: still work with teams off
    assert db.project_scope(n, org["pa"]) == "write"
    assert db.accessible_project_names(n) == [org["pa"]]


def test_remove_member_removes_access(db, org):
    db.remove_team_member("content", org["neutral"].id)
    assert db.project_scope(org["neutral"], "team-content") is None
    assert db.project_scope(org["neutral"], org["pa"]) == "write"


def test_private_space_rules(db, org):
    with pytest.raises(ValidationError):
        db.set_team_grant("dev", org["pa"], "read")
    with pytest.raises(ValidationError):
        db.ensure_private_space(org["human"].id, org["lead"].id)  # not a bot
    with pytest.raises(ValidationError):
        db.ensure_private_space(org["neutral"].id, org["hanti"].id)  # owner must be human
    assert private_space_name("Hanti Banty!") == "bot-hanti-banty"
    members = {m["username"]: m["scope"] for m in db.list_project_members(org["pa"])}
    assert members == {"p11-neutral6": "write", "p11-content-lead": "admin"}


def test_bots_cannot_be_leads_and_team_role_rules(db, org):
    with pytest.raises(ValidationError):
        db.add_team_member("dev", org["qa"].id, "lead")
    # a lead manages members of own team but cannot appoint leads or touch other teams
    db.add_team_member("content", org["human"].id, actor=org["lead"])
    with pytest.raises(ForbiddenError):
        db.add_team_member("content", org["human"].id, "lead", actor=org["lead"])
    with pytest.raises(ForbiddenError):
        db.add_team_member("dev", org["human"].id, actor=org["lead"])


def test_enforce_viewer_cannot_write_via_team(db, org):
    with pytest.raises(ForbiddenError):
        _ = db.require_project_access(org["neutral"], "Studio", "write")
    db.save("team-content", "decision", "Bot can write in its team space marker.", user=org["neutral"])


def test_shadow_viewer_write_logged(db, org, monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "shadow")
    assert db.require_project_access(org["neutral"], "Studio", "write") == "Studio"
    # membership itself is still enforced in shadow
    with pytest.raises(ForbiddenError):
        db.require_project_access(org["neutral"], "team-dev", "read")


def test_rename_and_delete_follow_grants(db, org):
    p = db.get_project_by_name("team-dev")
    db.update_project(p.id, new_name="team-dev2")
    assert db.project_scope(org["qa"], "team-dev2") == "write"
    assert not db.list_team_grants(project="team-dev")


# --- leak tests ------------------------------------------------------------------


def _blob(obj) -> str:
    return json.dumps(obj, default=str)


def _assert_only(blob: str, allowed: set[str], who: str, path: str):
    for key, marker in ALL.items():
        tag = marker.split()[0]
        if key not in allowed:
            assert tag not in blob, f"{who} saw {key} via {path}"


CONTENT_BOT_OK = {"content", "studio", "priv_a"}
DEV_BOT_OK = {"dev", "studio"}
FATHER_OK = {"content", "dev", "acme", "studio"}


@pytest.mark.parametrize("who,allowed", [("neutral", CONTENT_BOT_OK), ("qa", DEV_BOT_OK), ("father", FATHER_OK)])
def test_leak_db_and_mcp_paths(db, org, who, allowed):
    user = org[who]
    for mode in ("keyword", "semantic", "hybrid"):
        for q in ("marker", "ZQDEVONLY", "ZQACMEONLY", "ZQPRIVATEA", "ZQPRIVATEB", "ZQCONTENTONLY"):
            res = db.search(q, user=user, mode=mode, limit=50)
            _assert_only(_blob([m.to_dict() for m in res]), allowed, who, f"db.search/{mode}")
    out = _call(user, memory_tools.memory_search, query="marker", limit=50)
    _assert_only(_blob(out), allowed, who, "memory_search")
    for proj in ("team-dev", "team-content", "Acme", org["pa"], org["pb"], "Studio"):
        ctx = _call(user, memory_tools.memory_context, project=proj)
        _assert_only(_blob(ctx), allowed, who, f"memory_context/{proj}")
        s = _call(user, memory_tools.memory_search, query="marker", project=proj)
        _assert_only(_blob(s), allowed, who, f"memory_search/{proj}")
    names = {p["name"] for p in db.list_projects(user)}
    assert "team-dev" not in names or "dev" in allowed
    assert org["pb"] not in names
    assert db.list_memories(user, project="", status="all") is not None
    _assert_only(_blob([m.to_dict() for m in db.list_memories(user, project="", status="all")]),
                 allowed, who, "list_memories")


def test_negative_golden_question_qa_asks_about_neutral6(db, org):
    out = _call(org["qa"], memory_tools.memory_search, query="what did Neutral6 post yesterday?")
    assert "ZQPRIVATEA" not in _blob(out)
    assert not [m for m in out.get("memories", []) if m["project"] == org["pa"]]


@pytest.mark.parametrize("who,allowed", [("neutral", CONTENT_BOT_OK), ("qa", DEV_BOT_OK)])
def test_leak_http_paths(client, org, who, allowed):
    h = _h(org[f"{who}_tok"])
    for mode in ("keyword", "semantic", "hybrid"):
        r = client.get("/api/search", params={"q": "marker", "mode": mode, "limit": 50}, headers=h)
        assert r.status_code == 200
        _assert_only(r.text, allowed, who, f"/api/search/{mode}")
    for proj in ("team-dev", "team-content", "Acme", org["pa"], org["pb"], "Studio"):
        for path, params in (
            ("/api/search", {"q": "marker", "project": proj}),
            ("/api/context", {"project": proj}),
            ("/api/memories/datatable", {"project": proj}),
            ("/api/cognitive/graph", {"project": proj}),
            ("/api/memory/drafts", {"project": proj}),
        ):
            r = client.get(path, params=params, headers=h)
            assert r.status_code in (200, 400, 403, 404), (path, r.status_code)
            _assert_only(r.text, allowed, who, f"{path}/{proj}")
        r = client.post("/api/search-engine", json={"project": proj, "question": "what markers exist?"}, headers=h)
        assert r.status_code in (200, 400, 403), r.status_code
        _assert_only(r.text, allowed, who, f"/api/search-engine/{proj}")
    for path in ("/api/memories/datatable", "/api/cognitive/graph", "/api/memory/drafts"):
        r = client.get(path, headers=h)
        _assert_only(r.text, allowed, who, path)


# --- promote -----------------------------------------------------------------------


def test_promote_copies_with_provenance(db, org):
    src = db.search("ZQCONTENTONLY", user=org["lead"], mode="keyword")[0]
    new = db.promote_memory(src.id, "Studio", user=org["lead"])
    assert new.project == "Studio" and new.content == src.content and new.id != src.id
    assert any(f"centralbrain://memory/{src.id}" in e["ref"] for e in new.evidence)
    assert db.get(src.id).status == "active"  # source stays
    # bot: Viewer on Studio -> cannot promote into it; can promote into own private space
    with pytest.raises(ForbiddenError):
        db.promote_memory(src.id, "Studio", user=org["neutral"])
    mine = db.promote_memory(src.id, org["pa"], user=org["neutral"])
    assert mine.project == org["pa"] and mine.source == "ai_inferred"
    # cannot read the source -> looks like not found (no existence leak)
    dev = db.search("ZQDEVONLY", user=org["admin"], mode="keyword")[0]
    with pytest.raises(KeyError):
        db.promote_memory(dev.id, org["pa"], user=org["neutral"])


def test_promote_http(client, db, org):
    src = db.search("ZQCONTENTONLY", user=org["admin"], mode="keyword")[0]
    r = client.post(f"/api/memories/{src.id}/promote", json={"target": org["pa"]}, headers=_h(org["neutral_tok"]))
    assert r.status_code == 201 and r.json()["memory"]["project"] == org["pa"]
    r = client.post(f"/api/memories/{src.id}/promote", json={"target": "Acme"}, headers=_h(org["neutral_tok"]))
    assert r.status_code == 403
    dev = db.search("ZQDEVONLY", user=org["admin"], mode="keyword")[0]
    r = client.post(f"/api/memories/{dev.id}/promote", json={"target": org["pa"]}, headers=_h(org["neutral_tok"]))
    assert r.status_code == 404


# --- Teams UI ------------------------------------------------------------------------


def test_teams_ui_admin_and_lead(client, db, org):
    ha, hl, hh = _h(org["admin_tok"]), _h(org["lead_tok"]), _h(org["human_tok"])
    html = {"accept": "text/html"}
    r = client.get("/admin/teams", headers={**ha, **html})
    assert r.status_code == 200 and "coordination" in r.text
    r = client.get("/admin/teams", headers={**hl, **html})
    assert r.status_code == 200 and "content" in r.text and "/teams/dev" not in r.text
    assert client.get("/teams/content", headers={**hl, **html}).status_code == 200
    assert client.get("/teams/dev", headers={**hl, **html}).status_code == 403
    assert client.get("/teams/content", headers={**hh, **html}).status_code == 403
    # lead adds a member to own team
    r = client.post("/teams/content/members", data={"user_id": org["human"].id, "team_role": "member"},
                    headers=hl, follow_redirects=False)
    assert r.status_code == 303
    assert db.project_scope(org["human"], "team-content") == "write"
    # lead cannot appoint a lead, cannot change grants, cannot create teams
    r = client.post("/teams/content/members", data={"user_id": org["human"].id, "team_role": "lead"},
                    headers=hl, follow_redirects=False)
    assert r.status_code == 403
    r = client.post("/teams/content/grants", data={"project": "Acme", "scope": "read"}, headers=hl,
                    follow_redirects=False)
    assert r.status_code == 403
    assert client.post("/admin/teams", data={"slug": "x"}, headers=hl, follow_redirects=False).status_code == 403
    # shadow mode does not open team management to non-admins
    import os
    os.environ["CENTRALBRAIN_RBAC_MODE"] = "shadow"
    try:
        r = client.post("/teams/content/grants", data={"project": "Acme", "scope": "read"}, headers=hl,
                        follow_redirects=False)
        assert r.status_code == 403
    finally:
        os.environ["CENTRALBRAIN_RBAC_MODE"] = "enforce"
    # admin grants, removes
    r = client.post("/teams/dev/grants", data={"project": "Acme", "scope": "read", "lead_scope": ""},
                    headers=ha, follow_redirects=False)
    assert r.status_code == 303 and db.project_scope(org["qa"], "Acme") == "read"
    client.post("/teams/dev/grants/remove", data={"project": "Acme"}, headers=ha, follow_redirects=False)
    assert db.project_scope(org["qa"], "Acme") is None
    # bots get no UI and no team management
    assert client.post("/admin/teams", data={"slug": "y"}, headers=_h(org["qa_tok"])).status_code == 403


def test_project_page_shows_space_and_promote(client, db, org):
    html = {"accept": "text/html", **_h(org["admin_tok"])}
    p = db.get_project_by_name("Studio")
    r = client.get(f"/projects/{p.id}", headers=html)
    assert r.status_code == 200 and "cb-space" in r.text and "Shared" in r.text
    src = db.search("ZQCONTENTONLY", user=org["admin"], mode="keyword")[0]
    r = client.get(f"/memories/{src.id}", headers=html)
    assert r.status_code == 200 and "cb-promote" in r.text
    r = client.post(f"/projects/{p.id}/kind", data={"kind": "client"}, headers=_h(org["lead_tok"]),
                    follow_redirects=False)
    assert r.status_code == 403


def test_caps_include_team_spaces(db, org):
    from central_brain.web.caps import build_caps

    caps = build_caps(org["lead"], db)
    assert caps.scope("team-content") == "admin"
    assert caps.scope("Studio") == "write"
    assert caps.scope("team-dev") is None


# --- migration 0004 ---------------------------------------------------------------


def _scratch(dsn: str, name: str) -> str:
    admin = urlparse(dsn)._replace(path="/postgres").geturl()
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return urlparse(dsn)._replace(path=f"/{name}").geturl()


def _drop(dsn: str, name: str) -> None:
    admin = urlparse(dsn)._replace(path="/postgres").geturl()
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (name,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')


def test_migration_0004_downgrade_rules_and_rollback_stamp(monkeypatch):
    import os

    from alembic import command
    from central_brain.db import migrate

    dsn = (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p11_mig"
    url = _scratch(dsn, name)
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        # empty -> real downgrade works, and upgrade again
        command.downgrade(cfg, "0003_rbac_bootstrap")
        assert migrate.current_revision(url) == "0003_rbac_bootstrap"
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            conn.execute("INSERT INTO teams (slug, name) VALUES ('content', 'Content')")
            conn.execute(
                "INSERT INTO projects (name, description, notes, created_at, updated_at, kind) "
                "VALUES ('Studio', '', '', 'x', 'x', 'shared')"
            )
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0003_rbac_bootstrap")
        # rollback-stamp keeps data and moves only the marker
        assert migrate.rollback_stamp(url, "0003_rbac_bootstrap") == "0003_rbac_bootstrap"
        assert migrate.current_revision(url) == "0003_rbac_bootstrap"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM teams").fetchone()[0] == 1
        # re-upgrade is idempotent and keeps rows
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT kind FROM projects WHERE name = 'Studio'").fetchone()[0] == "shared"
        with pytest.raises(RuntimeError, match="only additive"):
            migrate.rollback_stamp(url, "0001_baseline")
        # a database ahead of the app: refuse unless explicitly allowed
        with psycopg.connect(url) as conn:
            conn.execute("UPDATE alembic_version SET version_num = '0099_future'")
            conn.commit()
        with pytest.raises(RuntimeError, match="newer than this app"):
            migrate.apply_migrations(url)
        monkeypatch.setenv("CENTRALBRAIN_ALLOW_SCHEMA_AHEAD", "1")
        res = migrate.apply_migrations(url)
        assert res.revision == "0099_future" and res.upgraded is False
    finally:
        _drop(dsn, name)
