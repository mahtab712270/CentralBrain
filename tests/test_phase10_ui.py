"""Phase 10: role-aware web UI, admin screens, token lifecycle.

Every UI test runs in both RBAC modes: the UI must reflect the strict
matrix in shadow mode too, while the server stays authoritative (shadow
still allows 2.0 behaviour, enforce denies).
"""

from __future__ import annotations

import logging
import re

import pytest
from central_brain import rbac
from central_brain.server import create_app
from central_brain.tools.runtime import configure
from central_brain.web.caps import Caps, build_caps
from central_brain.web.ui import apply_gates
from starlette.testclient import TestClient

P1 = "UiProjOne"
P2 = "UiProjTwo"
MODES = ("shadow", "enforce")
HTML = {"Accept": "text/html"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    rbac.reset_denial_cache()
    yield
    rbac.reset_denial_cache()


@pytest.fixture()
def client(db):
    configure(db=db)
    with TestClient(create_app(db=db)) as c:
        yield c


@pytest.fixture()
def people(db, admin_token):
    """One user per role. Tokens stay in memory, never printed."""
    db.ensure_project(P1)
    db.ensure_project(P2)
    owner = db.get_user_by_token(admin_token)
    out = {"owner": (owner, admin_token)}
    out["admin"] = db.create_user("ui-orgadmin", role="admin")
    out["viewer"] = db.create_user("ui-viewer", projects=[P1], project_scope="read")
    out["editor"] = db.create_user("ui-editor", projects=[P1], project_scope="write")
    editor = out["editor"][0]
    db.assign_project(editor.id, P2, "read")
    out["padmin"] = db.create_user("ui-padmin", projects=[P1], project_scope="admin")
    out["bot"] = db.create_user("ui-bot", role="service", projects=[P1], project_scope="write")
    return out


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **HTML}


def _sidebar(html: str) -> str:
    m = re.search(r'<ul class="navbar-nav[^"]*sidebar.*?</ul>', html, re.DOTALL)
    assert m, "sidebar missing"
    return m.group(0)


def _seed_memory(db, admin_token) -> int:
    owner = db.get_user_by_token(admin_token)
    return db.save(P1, "decision", "Phase 10 seed memory about role aware UI.", user=owner).id


# --- unit: gates + caps --------------------------------------------------


def test_apply_gates_keeps_drops_and_else():
    text = "a<!--cb:if memory.write-->W<!--cb:else-->R<!--cb:endif-->b<!--cb:if x.y-->X<!--cb:endif-->"
    assert apply_gates(text, None) == "aWbX"
    assert apply_gates(text, {"memory.write": True}) == "aWbX"
    assert apply_gates(text, {"memory.write": False, "x.y": False}) == "aRb"


def test_caps_follow_strict_matrix(db, people):
    P = rbac.P
    viewer = build_caps(people["viewer"][0], db)
    editor = build_caps(people["editor"][0], db)
    padmin = build_caps(people["padmin"][0], db)
    admin = build_caps(people["admin"][0], db)
    owner = build_caps(people["owner"][0], db)
    bot = build_caps(people["bot"][0], db)

    assert viewer.can(P.MEMORY_READ, P1) and not viewer.can(P.MEMORY_WRITE, P1)
    assert not viewer.can(P.MEMORY_READ, P2)
    assert editor.can(P.MEMORY_WRITE, P1) and not editor.can(P.MEMORY_WRITE, P2)
    assert editor.write_projects == [P1]
    assert not editor.can(P.MEMORY_DELETE, P1)
    assert padmin.can(P.MEMORY_DELETE, P1) and padmin.can(P.AUDIT_VIEW, P1)
    assert not padmin.can(P.AUDIT_VIEW, P2) and not padmin.can(P.USER_MANAGE)
    assert admin.can(P.USER_MANAGE) and admin.can(P.TOKEN_MANAGE) and admin.can(P.PROJECT_MEMBERS, P1)
    # Org admin has no implicit project data access.
    assert not admin.can(P.MEMORY_READ, P1) and not admin.can(P.OPS_REPROCESS)
    assert owner.can(P.OPS_REPROCESS) and owner.can(P.MEMORY_DELETE, P2)
    assert not bot.can(P.MEMORY_READ, P1)  # bots never use the web UI
    assert [c.role_label for c in (owner, admin, viewer, bot)] == ["Owner", "Admin", "Member", "Bot"]
    assert isinstance(viewer, Caps)


# --- navigation per role -------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_sidebar_and_topbar_per_role(client, people, monkeypatch, mode):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)

    def nav(who: str) -> tuple[str, str]:
        r = client.get("/memories", headers=_h(people[who][1]))
        assert r.status_code == 200, (who, r.status_code)
        return _sidebar(r.text), r.text

    side, page = nav("owner")
    for href in ("/users", "/admin/tokens", "/admin/memberships", "/admin/roles", "/audit", "/memories/new"):
        assert f'href="{href}"' in side
    assert "Operations" in side and "Reprocess" in side
    assert "cb-rbac-mode" in page and f"RBAC {mode}" in page
    assert 'data-role="super_admin">Owner<' in page

    side, page = nav("admin")
    assert 'href="/admin/tokens"' in side and 'href="/admin/memberships"' in side
    assert "Operations" not in side
    assert 'href="/memories/new"' not in side  # no project memberships
    assert f"RBAC {mode}" in page and ">Admin<" in page

    side, page = nav("viewer")
    assert 'href="/memories/new"' not in side and 'href="/memories/analyze"' not in side
    assert 'href="/memories/drafts"' in side
    assert 'href="/users"' not in side and "Project admin" not in side
    assert "cb-rbac-mode" not in page and ">Member<" in page
    assert 'href="/memories/new"' not in page  # New button hidden on the index too

    side, _ = nav("editor")
    assert 'href="/memories/new"' in side and 'href="/users"' not in side

    side, _ = nav("padmin")
    assert "Project admin" in side
    assert f'href="/audit?project={P1}"' in side
    assert f'href="/admin/search-stats?project={P1}"' in side
    assert 'href="/users"' not in side


def test_bot_cannot_sign_in(client, people):
    r = client.post("/login", data={"token": people["bot"][1]}, follow_redirects=False)
    assert r.status_code == 303 and "error" in r.headers["location"]


# --- action buttons -------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_memory_page_buttons_follow_project_role(client, db, admin_token, people, monkeypatch, mode):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
    mid = _seed_memory(db, admin_token)
    edit, supersede, delete = (
        f'href="/memories/{mid}/edit"',
        f'action="/memories/{mid}/supersede"',
        f'action="/memories/{mid}/delete"',
    )
    v = client.get(f"/memories/{mid}", headers=_h(people["viewer"][1])).text
    assert edit not in v and supersede not in v and delete not in v
    assert "cb-readonly" in v and "cb-delete-locked" in v
    assert f'action="/memories/{mid}/feedback"' not in v
    assert f'action="/memories/{mid}/verify"' not in v

    e = client.get(f"/memories/{mid}", headers=_h(people["editor"][1])).text
    assert edit in e and supersede in e and delete not in e
    assert f'action="/memories/{mid}/verify"' in e

    a = client.get(f"/memories/{mid}", headers=_h(people["padmin"][1])).text
    assert edit in a and supersede in a and delete in a

    o = client.get(f"/memories/{mid}", headers=_h(admin_token)).text
    assert delete in o


@pytest.mark.parametrize("mode", MODES)
def test_server_stays_authoritative(client, db, admin_token, people, monkeypatch, mode):
    """UI hides the action in both modes; the server decides per mode."""
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
    _seed_memory(db, admin_token)
    r = client.post(
        "/api/save",
        json={"project": P1, "category": "decision", "content": f"viewer save attempt in {mode} mode"},
        headers={"Authorization": f"Bearer {people['viewer'][1]}"},
    )
    assert r.status_code == (403 if mode == "enforce" else 201)


def test_new_memory_lists_only_write_projects(client, people):
    html = client.get("/memories/new", headers=_h(people["editor"][1])).text
    select = re.search(r'<select id="project".*?</select>', html, re.DOTALL)
    assert select and P1 in select.group(0) and P2 not in select.group(0)
    viewer = client.get("/memories/new", headers=_h(people["viewer"][1])).text
    assert "cb-no-write" in viewer and "Viewer" in viewer


@pytest.mark.parametrize("mode", MODES)
def test_eval_actions_need_editor(client, people, monkeypatch, mode):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
    v = client.get(f"/eval?project={P1}", headers=_h(people["viewer"][1])).text
    assert 'action="/eval/run"' not in v and 'action="/eval/questions"' not in v
    assert "cb-eval-locked" in v
    e = client.get(f"/eval?project={P1}", headers=_h(people["editor"][1])).text
    assert 'action="/eval/run"' in e and 'action="/eval/questions"' in e


def test_project_page_shows_role_and_admin_tools(client, db, people):
    pid = next(p["id"] for p in db.list_projects(None) if p["name"] == P1)
    a = client.get(f"/projects/{pid}", headers=_h(people["padmin"][1])).text
    assert "cb-project-admin-tools" in a and f"/audit?project={P1}" in a and "Project admin" in a
    v = client.get(f"/projects/{pid}", headers=_h(people["viewer"][1])).text
    assert "cb-project-admin-tools" not in v and "Viewer" in v
    assert 'action="/projects/' not in v


# --- project admin views ----------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_project_admin_audit_and_stats_own_project_only(client, people, monkeypatch, mode):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
    tok = people["padmin"][1]
    r = client.get(f"/audit?project={P1}", headers=_h(tok))
    assert r.status_code == 200 and f"Audit log · {P1}" in r.text
    assert '<select class="form-select" name="project"' in r.text
    assert client.get(f"/audit?project={P2}", headers=_h(tok)).status_code == 403
    assert client.get("/audit", headers=_h(tok)).status_code == 403
    assert client.get(f"/admin/search-stats?project={P1}", headers=_h(tok)).status_code == 200
    assert client.get("/admin/search-stats", headers=_h(tok)).status_code == 403
    mine = client.get("/my/projects", headers=_h(tok)).text
    assert f"/audit?project={P1}" in mine
    ed = client.get("/my/projects", headers=_h(people["editor"][1])).text
    assert "/audit?project=" not in ed and P2 in ed


# --- admin screens ----------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_admin_screens_access(client, people, monkeypatch, mode):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
    for path in ("/admin/tokens", "/admin/memberships", "/admin/roles"):
        for who in ("owner", "admin"):
            r = client.get(path, headers=_h(people[who][1]))
            assert r.status_code == 200, (path, who)
        for who in ("viewer", "editor", "padmin"):
            assert client.get(path, headers=_h(people[who][1])).status_code == 403, (path, who)
    roles = client.get("/admin/roles", headers=_h(people["admin"][1])).text
    assert "cb-matrix" in roles and "memory.delete" in roles and f"<strong>{mode}</strong>" in roles


def test_tokens_screen_lists_state_and_guards_owner(client, people):
    html = client.get("/admin/tokens", headers=_h(people["admin"][1])).text
    for name in ("ui-viewer", "ui-bot", "admin"):
        assert name in html
    assert "Owner only" in html  # org admin cannot touch the owner's token
    owner_id = people["owner"][0].id
    assert f'action="/users/{owner_id}/regen"' not in html
    owner_view = client.get("/admin/tokens", headers=_h(people["owner"][1])).text
    assert f'action="/users/{owner_id}/regen"' in owner_view
    # never leak hashes or tokens
    for _who, (_u, tok) in people.items():
        assert tok not in html and tok not in owner_view


def test_set_token_expiry_rules(client, db, people):
    admin_h = _h(people["admin"][1])
    vid, bid = people["viewer"][0].id, people["bot"][0].id
    r = client.post(f"/users/{vid}/expiry", data={"days": "30"}, headers=admin_h, follow_redirects=False)
    assert r.status_code == 303 and "message=" in r.headers["location"]
    row = next(t for t in db.list_token_status() if t["id"] == vid)
    assert row["expires_at"] and 29 <= row["days_left"] <= 30
    r = client.post(f"/users/{vid}/expiry", data={"days": "never"}, headers=admin_h, follow_redirects=False)
    assert next(t for t in db.list_token_status() if t["id"] == vid)["expires_at"] == ""
    for bad in ("never", "365"):
        r = client.post(f"/users/{bid}/expiry", data={"days": bad}, headers=admin_h, follow_redirects=False)
        assert "error=" in r.headers["location"]
    r = client.post(f"/users/{people['owner'][0].id}/expiry", data={"days": "7"}, headers=admin_h)
    assert r.status_code == 403
    r = client.post(f"/users/{vid}/expiry", data={"days": "7"}, headers=_h(people["padmin"][1]))
    assert r.status_code == 403
    actions = [a["action"] for a in db.list_audit(project="", username="", action="token.expiry", limit=10)]
    assert actions and set(actions) == {"token.expiry"}


def test_rotate_shows_token_once_no_store_and_not_logged(client, db, people, caplog):
    caplog.set_level(logging.DEBUG)
    vid, old = people["viewer"][0].id, people["viewer"][1]
    r = client.post(f"/users/{vid}/regen", headers=_h(people["admin"][1]))
    assert r.status_code == 200
    assert "no-store" in r.headers.get("cache-control", "")
    new = re.search(r'id="token">([^<]+)<', r.text).group(1)
    assert new and new != old
    assert db.get_user_by_token(old) is None and db.get_user_by_token(new) is not None
    assert new not in caplog.text and old not in caplog.text
    # the tokens screen never shows it again
    assert new not in client.get("/admin/tokens", headers=_h(people["admin"][1])).text


def test_rotated_expired_human_token_works(db, people):
    vid = people["viewer"][0].id
    with db.connect() as conn:
        conn.execute("UPDATE users SET token_expires_at = NOW() - INTERVAL '1 day' WHERE id = %s", (vid,))
        conn.commit()
    assert db.get_user_by_token(people["viewer"][1]) is None
    new = db.regenerate_token(vid)
    assert db.get_user_by_token(new) is not None


def test_revoke_from_tokens_screen_returns_there(client, db, people):
    vid = people["viewer"][0].id
    r = client.post(
        f"/users/{vid}/revoke", data={"next": "/admin/tokens"}, headers=_h(people["admin"][1]),
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/admin/tokens?message=")
    assert db.get_user_by_token(people["viewer"][1]) is None
    state = next(t for t in db.list_token_status() if t["id"] == vid)["state"]
    assert state == "revoked"


@pytest.mark.parametrize("mode", MODES)
def test_self_service_account_and_rotation(client, db, people, monkeypatch, mode):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
    _u, old = people["editor"]
    page = client.get("/account", headers=_h(old)).text
    assert "cb-account-role" in page and P1 in page and "Editor" in page and old not in page
    r = client.post("/account/token", headers=_h(old))
    assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
    new = re.search(r'id="token">([^<]+)<', r.text).group(1)
    assert db.get_user_by_token(old) is None and db.get_user_by_token(new) is not None
    assert "set-cookie" in r.headers  # stays signed in with the new token
    # a bot cannot use self-service rotation
    assert client.post("/account/token", headers=_h(people["bot"][1])).status_code == 403


def test_memberships_grid_and_safe_redirect(client, db, people):
    admin_h = _h(people["admin"][1])
    html = client.get("/admin/memberships", headers=admin_h).text
    assert "cb-membership-grid" in html and P1 in html and P2 in html and "ui-bot" in html
    pid = next(p["id"] for p in db.list_projects(None) if p["name"] == P2)
    r = client.post(
        f"/projects/{pid}/assign-user",
        data={"username": "ui-viewer", "scope": "write", "next": "/admin/memberships"},
        headers=admin_h, follow_redirects=False,
    )
    assert r.headers["location"].startswith("/admin/memberships?message=")
    assert db.user_project_scopes(people["viewer"][0].id)[P2] == "write"
    r = client.post(
        f"/projects/{pid}/members/remove",
        data={"username": "ui-viewer", "next": "https://evil.example/x"},
        headers=admin_h, follow_redirects=False,
    )
    assert r.headers["location"].startswith(f"/projects/{pid}?message=")
    assert P2 not in db.user_project_scopes(people["viewer"][0].id)


def test_projects_index_shows_your_role(client, people):
    html = client.get("/projects", headers=_h(people["editor"][1])).text
    assert "Your role" in html and "Editor" in html and "Viewer" in html
    assert 'href="/projects/new"' not in html
    assert 'href="/projects/new"' in client.get("/projects", headers=_h(people["admin"][1])).text


def test_new_bot_form_preselects_service(client, people):
    html = client.get("/users/new?role=service", headers=_h(people["admin"][1])).text
    assert "Create bot" in html and re.search(r'value="service"\s+selected', html)


def test_new_routes_declared_in_matrix():
    for name in (
        "account_get", "account_token_rotate", "my_projects_get", "admin_tokens_get",
        "users_expiry", "admin_memberships_get", "admin_roles_get",
    ):
        assert name in rbac.ENDPOINT_PERMISSIONS


def test_users_screen_filters_by_role_and_shows_project_roles(client, people):
    html = client.get("/users?role=service", headers=_h(people["admin"][1])).text
    assert "ui-bot" in html and "ui-viewer" not in html
    full = client.get("/users", headers=_h(people["admin"][1])).text
    assert f"{P1} · Editor" in full and f"{P2} · Viewer" in full and "Bot / service" in full
