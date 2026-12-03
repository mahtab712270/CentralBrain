"""Phase 11.2: bot identities, overlap rotation, quarantine, limits, attribution,
write policy, bot MCP tools, Bots UI, migration 0005."""

from __future__ import annotations

import json
from urllib.parse import urlparse

import psycopg
import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.bot_guard import make_guard
from central_brain.models import ForbiddenError, ValidationError
from central_brain.server import create_app
from central_brain.tools import bots as bot_tools
from central_brain.tools import memory as memory_tools
from central_brain.tools.runtime import configure
from starlette.testclient import TestClient

M_ACME = "ZQB-ACME invoice rule marker"
M_DEV = "ZQB-DEV deploy marker"
M_CONTENT = "ZQB-CONTENT caption marker"
M_STUDIO = "ZQB-STUDIO brand voice marker"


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
    monkeypatch.setenv("MEMORY_LLM_PROVIDER", "none")
    rbac.reset_denial_cache()
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    yield
    rbac.reset_denial_cache()
    rbac.set_bot_guard(None)


def _call(user, fn, **kwargs):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kwargs))
    finally:
        reset_current_user(ctx)


def _h(tok):
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.seed_default_spaces(actor=admin)
    lead, lead_tok = db.create_user("p11b-lead", role="user")
    other, other_tok = db.create_user("p11b-other", role="user")
    db.add_team_member("content", lead.id, "lead")
    bot, bot_tok, space = db.create_bot("p11b-writer", owner_user_id=lead.id, team="content",
                                        purpose="writes captions", default_project="Acme", actor=admin)
    dev, dev_tok, dev_space = db.create_bot("p11b-dev", owner_user_id=admin.id, team="dev", actor=admin)
    db.assign_project(bot.id, "Acme", "write")
    db.save("Acme", "decision", M_ACME, user=admin)
    db.save("team-dev", "decision", M_DEV, user=admin)
    db.save("team-content", "decision", M_CONTENT, user=admin)
    db.save("Studio", "decision", M_STUDIO, user=admin)
    return {"admin": admin, "admin_tok": admin_token, "lead": lead, "lead_tok": lead_tok,
            "other": other, "other_tok": other_tok, "bot": bot, "bot_tok": bot_tok, "space": space,
            "dev": dev, "dev_tok": dev_tok, "dev_space": dev_space}


@pytest.fixture()
def client(db):
    configure(db=db)
    with TestClient(create_app(db=db)) as c:
        yield c


# --- registry -------------------------------------------------------------------


def test_create_bot_profile_team_space(db, org):
    bot = org["bot"]
    assert bot.is_service
    prof = db.get_bot_profile(bot.id)
    assert prof["team"] == "content" and prof["owner_username"] == "p11b-lead"
    assert prof["status"] == "active" and prof["limits"]["search_per_min"] == 120
    assert org["space"] == "bot-p11b-writer"
    assert db.get_project_by_name(org["space"]).kind == "private"
    scopes = db.effective_project_scopes(bot)
    assert scopes[org["space"]] == "write"
    assert scopes["team-content"] == "write"
    assert "team-dev" not in scopes
    assert db.get_user_by_token(org["bot_tok"]).id == bot.id
    with pytest.raises(ValidationError):
        db.create_bot("p11b-bad", owner_user_id=org["dev"].id, actor=org["admin"])  # owner must be human


def test_list_bots_and_manage_rights(db, org):
    names = {b["username"] for b in db.list_bots()}
    assert {"p11b-writer", "p11b-dev"} <= names
    mine = db.list_bots(owner_user_id=org["lead"].id)
    assert [b["username"] for b in mine] == ["p11b-writer"]
    assert mine[0]["days_left"] is not None and 80 <= mine[0]["days_left"] <= 91
    assert db.can_manage_bot(org["lead"], org["bot"].id)
    assert not db.can_manage_bot(org["other"], org["bot"].id)
    assert not db.can_manage_bot(org["dev"], org["bot"].id)
    assert db.can_manage_bot(org["admin"], org["dev"].id)


# --- overlap rotation -------------------------------------------------------------


def test_overlap_rotation_promotes_on_first_use(db, org):
    old = org["bot_tok"]
    new = db.rotate_with_overlap(org["bot"].id, actor=org["lead"])
    assert db.get_user_by_token(old).id == org["bot"].id  # old still works during overlap
    assert db.get_user_by_token(new).id == org["bot"].id  # first use promotes
    assert db.get_user_by_token(old) is None  # old stops
    assert db.get_user_by_token(new).id == org["bot"].id  # new keeps working
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM user_tokens WHERE user_id = %s AND revoked_at IS NULL",
                         (org["bot"].id,)).fetchone()["n"]
    assert n == 0


def test_overlap_ends_after_72h(db, org):
    old = org["bot_tok"]
    new = db.rotate_with_overlap(org["bot"].id, actor=org["admin"])
    with db.connect() as conn:
        conn.execute("UPDATE user_tokens SET created_at = NOW() - INTERVAL '73 hours' WHERE user_id = %s",
                     (org["bot"].id,))
        conn.commit()
    assert db.get_user_by_token(old) is None
    assert db.get_user_by_token(new).id == org["bot"].id


def test_second_rotation_replaces_pending(db, org):
    t1 = db.rotate_with_overlap(org["bot"].id, actor=org["admin"])
    t2 = db.rotate_with_overlap(org["bot"].id, actor=org["admin"])
    assert db.get_user_by_token(t1) is None
    assert db.get_user_by_token(t2).id == org["bot"].id


def test_rotation_rights(db, org):
    with pytest.raises(ForbiddenError):
        db.rotate_with_overlap(org["bot"].id, actor=org["other"])


def test_last_used_recorded(db, org):
    db.get_user_by_token(org["bot_tok"])
    row = [b for b in db.list_bots() if b["username"] == "p11b-writer"][0]
    assert row["token_last_used_at"]


# --- quarantine -------------------------------------------------------------------------


def test_quarantine_blocks_tokens_and_hides_drafts(db, org):
    from central_brain.intelligence.memory import MemoryIntelligence

    d = MemoryIntelligence(db).propose(project="Acme", category="decision",
                                       content="ZQB quarantined bot draft", user=org["bot"])
    assert d.draft_id
    ids = [x.id for x in db.list_memory_drafts(status="pending", user=org["admin"])]
    assert d.draft_id in ids
    db.set_bot_status(org["bot"].id, "quarantined", actor=org["lead"])
    assert db.get_user_by_token(org["bot_tok"]) is None
    ids = [x.id for x in db.list_memory_drafts(status="pending", user=org["admin"])]
    assert d.draft_id not in ids
    with pytest.raises(ForbiddenError):
        db.set_bot_status(org["bot"].id, "active", actor=org["other"])
    db.set_bot_status(org["bot"].id, "active", actor=org["admin"])
    assert db.get_user_by_token(org["bot_tok"]).id == org["bot"].id


# --- write policy ---------------------------------------------------------------------


def test_bot_direct_write_rules(db, org):
    bot = org["bot"]
    db.save(org["space"], "decision", "ZQB private direct", user=bot)
    db.save("team-content", "decision", "ZQB team direct", user=bot)
    with pytest.raises(ForbiddenError, match="review"):
        db.save("Acme", "decision", "ZQB acme direct", user=bot)
    # humans still write directly
    db.save("Acme", "decision", "ZQB human direct", user=org["admin"])
    mem = db.search("ZQB-ACME", project="Acme", user=org["admin"])[0]
    with pytest.raises(ForbiddenError):
        db.update(mem.id, content="changed by bot", user=bot)


def test_memory_save_tool_makes_draft_for_client(db, org):
    out = _call(org["bot"], memory_tools.memory_save, project="Acme", category="decision",
                content="ZQB bot proposes via tool")
    assert out.get("review_required") is True and out.get("draft_id")
    out2 = _call(org["bot"], memory_tools.memory_save, project=org["space"], category="decision",
                 content="ZQB bot private via tool")
    assert out2.get("id") or (out2.get("memory") or {}).get("id")


def test_policy_flag_off(db, org, monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_BOT_DRAFT_POLICY", "off")
    db.save("Acme", "decision", "ZQB acme direct allowed when off", user=org["bot"])


def test_only_humans_confirm_client_drafts(db, org):
    from central_brain.intelligence.memory import MemoryIntelligence

    intel = MemoryIntelligence(db)
    d = intel.propose(project="Acme", category="decision", content="ZQB confirm me", user=org["bot"])
    with pytest.raises(ForbiddenError, match="Only people"):
        intel.confirm_draft(d.draft_id, user=org["bot"])
    with pytest.raises(ForbiddenError, match="Only people"):
        intel.reject_draft(d.draft_id, user=org["bot"])
    out = intel.confirm_draft(d.draft_id, user=org["admin"])
    assert out


def test_promote_by_bot_into_shared_is_draft(db, org):
    from central_brain.models import MemoryDraft

    db.add_team_member("content", org["bot"].id, "member")
    m = db.save("team-content", "decision", "ZQB promote me", user=org["bot"])
    db.set_team_grant("content", "Studio", "write")
    out = db.promote_memory(m.id, "Studio", user=org["bot"])
    assert isinstance(out, MemoryDraft) and out.project == "Studio"
    human = db.promote_memory(m.id, "Studio", user=org["admin"])
    assert not isinstance(human, MemoryDraft)


# --- attribution -----------------------------------------------------------------------


def test_created_via_stamped(db, org, client):
    m = _call(org["bot"], memory_tools.memory_save, project=org["space"], category="decision",
              content="ZQB via mcp marker")
    mid = m.get("id") or m["memory"]["id"]
    r = client.post("/api/save", json={"project": org["space"], "category": "decision",
                                           "content": "ZQB via api marker"}, headers=_h(org["bot_tok"]))
    assert r.status_code == 201, r.text
    with db.connect() as conn:
        via = {row["content"]: row["created_via"] for row in conn.execute(
            "SELECT content, created_via FROM memories WHERE content LIKE 'ZQB via%%'").fetchall()}
    assert via["ZQB via mcp marker"] == "mcp"
    assert via["ZQB via api marker"] == "api"
    assert mid


def test_api_save_client_is_draft(client, org):
    r = client.post("/api/save", json={"project": "Acme", "category": "decision",
                                           "content": "ZQB api draft marker"}, headers=_h(org["bot_tok"]))
    assert r.status_code == 202, r.text
    assert r.json()["review_required"] is True


# --- limits -------------------------------------------------------------------------------


def test_limits_and_allow_list(db, org):
    db.set_bot_limits(org["bot"].id, {"search_per_min": 2, "writes_per_hour": 1, "drafts_per_day": 1,
                                      "tools": "memory_search, agent_context"}, actor=org["admin"])
    with pytest.raises(ForbiddenError):
        db.set_bot_limits(org["bot"].id, {}, actor=org["lead"])
    with pytest.raises(ValidationError):
        db.set_bot_limits(org["bot"].id, {"search_per_min": 0}, actor=org["admin"])
    rbac.set_bot_guard(make_guard(db))
    bot = org["bot"]
    assert "error" not in _call(bot, bot_tools.agent_context, project="Acme")
    assert "error" not in _call(bot, memory_tools.memory_search, query="ZQB", project="Acme")
    over = _call(bot, memory_tools.memory_search, query="ZQB", project="Acme")
    assert "Rate limit" in over["error"]
    blocked = _call(bot, memory_tools.memory_save, project=org["space"], category="decision", content="x y z")
    assert "allow-list" in blocked["error"]
    assert _call(bot, bot_tools.whoami)["username"] == "p11b-writer"  # always allowed
    # drafts/day
    from central_brain.intelligence.memory import MemoryIntelligence

    MemoryIntelligence(db).propose(project="Acme", category="decision", content="ZQB quota one", user=bot)
    with pytest.raises(ValidationError, match="Draft limit"):
        MemoryIntelligence(db).propose(project="Acme", category="decision", content="ZQB quota two", user=bot)


def test_humans_not_limited(db, org):
    rbac.set_bot_guard(make_guard(db))
    for _ in range(5):
        assert "error" not in _call(org["admin"], memory_tools.memory_search, query="ZQB", project="Acme")


# --- MCP tools ----------------------------------------------------------------------------


def test_whoami_and_team_list(db, org):
    me = _call(org["bot"], bot_tools.whoami)
    assert me["is_bot"] and me["bot"]["team"] == "content" and me["bot"]["responsible"] == "p11b-lead"
    assert {s["project"] for s in me["spaces"]} >= {org["space"], "team-content", "Studio", "Acme"}
    teams = _call(org["bot"], bot_tools.team_list)
    assert [t["slug"] for t in teams["teams"]] == ["content"]
    all_teams = _call(org["admin"], bot_tools.team_list)
    assert all_teams["count"] >= 4


def test_agent_context_order_and_leaks(db, org):
    db.save(org["space"], "decision", "ZQB-PRIV writer note", user=org["bot"])
    db.save(org["dev_space"], "decision", "ZQB-PRIVDEV dev note", user=org["dev"])
    out = _call(org["bot"], bot_tools.agent_context, focus="marker")
    order = [s["project"] for s in out["sections"]]
    assert order[0] == org["space"]
    assert order.index("team-content") < order.index("Acme") < order.index("Studio")
    text = json.dumps(out)
    for leak in (M_DEV, "ZQB-PRIVDEV", org["dev_space"]):
        assert leak not in text
    dev = _call(org["dev"], bot_tools.agent_context, project="")
    dtext = json.dumps(dev)
    for leak in (M_CONTENT, M_ACME, "ZQB-PRIV writer", org["space"]):
        assert leak not in dtext
    denied = _call(org["dev"], bot_tools.agent_context, project="Acme")
    assert "error" in denied


def test_memory_promote_tool(db, org):
    m = db.save("team-content", "decision", "ZQB promote via tool", user=org["bot"])
    out = _call(org["bot"], bot_tools.memory_promote, memory_id=m.id, target=org["space"])
    assert out["memory"]["project"] == org["space"]
    hidden = db.save("team-dev", "decision", "ZQB dev secret promote", user=org["admin"])
    out2 = _call(org["bot"], bot_tools.memory_promote, memory_id=hidden.id, target=org["space"])
    assert "not found" in out2["error"]


# --- UI -----------------------------------------------------------------------------------


def test_bots_ui_create_shows_token_once(client, db, org):
    page = client.get("/admin/bots", headers=_h(org["admin_tok"]))
    assert page.status_code == 200 and "p11b-writer" in page.text and "New bot" in page.text
    r = client.post("/admin/bots/new", data={"username": "p11b-ui", "owner_user_id": str(org["lead"].id),
                                             "team": "content", "purpose": "ui test"},
                    headers=_h(org["admin_tok"]), follow_redirects=False)
    assert r.status_code == 200, r.text
    assert "no-store" in r.headers.get("cache-control", "")
    assert "shown <strong>once</strong>" in r.text
    import re

    token = re.search(r'id="token">([^<]+)<', r.text).group(1).strip()
    assert db.get_user_by_token(token).username == "p11b-ui"
    listing = client.get("/admin/bots", headers=_h(org["admin_tok"])).text
    assert token not in listing
    # lead sees only their bots; cannot create
    lead_page = client.get("/admin/bots", headers=_h(org["lead_tok"]))
    assert lead_page.status_code == 200 and "p11b-writer" in lead_page.text and "p11b-dev" not in lead_page.text
    assert client.get("/admin/bots/new", headers=_h(org["lead_tok"])).status_code == 403
    # bot cannot use the screen
    assert client.get("/admin/bots", headers=_h(org["bot_tok"])).status_code in (403, 401)


def test_bots_ui_rotate_and_quarantine(client, db, org):
    r = client.post(f"/admin/bots/{org['bot'].id}/rotate", headers=_h(org["lead_tok"]))
    assert r.status_code == 200 and "no-store" in r.headers.get("cache-control", "")
    r2 = client.post(f"/admin/bots/{org['bot'].id}/rotate", headers=_h(org["other_tok"]))
    assert r2.status_code == 403
    r3 = client.post(f"/admin/bots/{org['bot'].id}/quarantine", headers=_h(org["lead_tok"]), follow_redirects=False)
    assert r3.status_code == 303
    assert db.get_bot_profile(org["bot"].id)["status"] == "quarantined"
    r4 = client.post(f"/admin/bots/{org['bot'].id}/limits", data={"search_per_min": "5"},
                     headers=_h(org["lead_tok"]))
    assert r4.status_code == 403


def test_register_existing_bot(db, org):
    legacy, _tok = db.create_user("p11b-legacy", role="service")
    space = db.register_existing_bot(legacy.id, owner_user_id=org["admin"].id, team="dev", actor=org["admin"])
    assert space == "bot-p11b-legacy"
    assert db.get_bot_profile(legacy.id)["team"] == "dev"
    assert db.bot_tokens_expiring(days=365) >= 1


# --- migration 0005 -----------------------------------------------------------------------


def _scratch(dsn: str, name: str) -> str:
    u = urlparse(dsn)
    admin_url = u._replace(path="/postgres").geturl()
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    return u._replace(path=f"/{name}").geturl()


def test_migration_0005_rules_and_rollback_stamp():
    import os

    from alembic import command
    from central_brain.db import migrate

    dsn = (os.environ.get("CENTRALBRAIN_TEST_DATABASE_URL") or "").strip()
    if not dsn:
        pytest.skip("no test database")
    name = "cb_p112_mig"
    url = _scratch(dsn, name)
    try:
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        cfg = migrate.alembic_config(url)
        command.downgrade(cfg, "0004_teams_spaces")
        assert migrate.current_revision(url) == "0004_teams_spaces"
        migrate.apply_migrations(url)
        with psycopg.connect(url) as conn:
            uid = conn.execute(
                "INSERT INTO users (username, role, status, token_hash, created_at, updated_at) "
                "VALUES ('b', 'service', 'active', 'h1', 'x', 'x') RETURNING id"
            ).fetchone()[0]
            conn.execute("INSERT INTO bot_profiles (user_id) VALUES (%s)", (uid,))
            conn.commit()
        with pytest.raises(Exception, match="Refusing downgrade"):
            command.downgrade(cfg, "0004_teams_spaces")
        assert migrate.rollback_stamp(url, "0004_teams_spaces") == "0004_teams_spaces"
        with psycopg.connect(url) as conn:
            assert conn.execute("SELECT count(*) FROM bot_profiles").fetchone()[0] == 1
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
        assert migrate.rollback_stamp(url, "0003_rbac_bootstrap") == "0003_rbac_bootstrap"
        migrate.apply_migrations(url)
        assert migrate.current_revision(url) == "0014_notifications"
    finally:
        u = urlparse(dsn)
        with psycopg.connect(u._replace(path="/postgres").geturl(), autocommit=True) as conn:
            conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
