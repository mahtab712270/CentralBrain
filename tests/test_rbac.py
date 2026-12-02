"""Phase 8 RBAC: permission matrix, write-scope gap, roles, shadow mode."""

from __future__ import annotations

import json

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.models import ForbiddenError
from central_brain.server import create_app, mcp
from central_brain.tools import memory as memory_tools
from central_brain.tools import modules as module_tools
from central_brain.tools.runtime import configure
from starlette.testclient import TestClient

PROJECT = "RbacProj"


@pytest.fixture(autouse=True)
def _enforce(monkeypatch):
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


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _member(db, name: str, scope: str, role: str = "user"):
    user, token = db.create_user(name, role=role, projects=[PROJECT], project_scope=scope)
    return user, token


def _call(user, fn, **kwargs):
    ctx = set_current_user(user)
    try:
        return json.loads(fn(**kwargs))
    finally:
        reset_current_user(ctx)


def _admin(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    assert admin is not None
    return admin


def _seed(db, admin_token) -> int:
    admin = _admin(db, admin_token)
    db.ensure_project(PROJECT)
    mem = db.save(PROJECT, "decision", "RBAC seed memory about service layering.", user=admin)
    return mem.id


def _module_category() -> str:
    from central_brain import models

    return sorted(getattr(models, "MODULE_CATEGORIES", {"feature"}))[0]


def _module_stack() -> str:
    from central_brain import models

    return sorted(getattr(models, "MODULE_STACKS", {"aspnet-mvc5"}))[0]


# --- coverage guards ------------------------------------------------------


def test_every_mcp_tool_declares_a_permission():
    tools = {t.name for t in mcp._tool_manager.list_tools()}
    missing = sorted(tools - set(rbac.TOOL_PERMISSIONS))
    assert not missing, f"MCP tools without an RBAC permission: {missing}"
    for name in tools:
        fn = mcp._tool_manager.get_tool(name).fn
        assert getattr(fn, "__rbac_permission__", None) is not None, name


def test_every_core_route_declares_a_permission(db):
    from central_brain.web.ui import create_ui_routes
    from starlette.routing import Route

    for route in create_ui_routes(db):
        if isinstance(route, Route):
            assert route.endpoint.__name__ in rbac.ENDPOINT_PERMISSIONS, route.path
    # strict mode raises on an undeclared endpoint
    async def undeclared(_):  # pragma: no cover - never called
        return None

    with pytest.raises(RuntimeError, match="no permission"):
        rbac.protect_routes([Route("/x", undeclared)])


def test_matrix_roles_are_consistent():
    assert set(rbac.GLOBAL_ROLES) == {"super_admin", "admin", "user", "service"}
    assert rbac.PROJECT_SCOPE[rbac.Permission.MEMORY_DELETE] == "admin"
    assert rbac.PROJECT_SCOPE[rbac.Permission.MEMORY_WRITE] == "write"
    assert "admin" not in rbac.GLOBAL_GRANTS[rbac.Permission.OPS_REPROCESS]
    assert "service" not in rbac.GLOBAL_GRANTS[rbac.Permission.UI_LOGIN]
    rows = rbac.describe_matrix()
    assert any(r["permission"] == "memory.delete" and r["project_role"] == "Project admin" for r in rows)


# --- write-scope gap (MCP) -----------------------------------------------


def test_viewer_can_read_but_not_write_via_mcp(db, admin_token):
    mid = _seed(db, admin_token)
    viewer, _ = _member(db, "rbac-viewer", "read")
    res = _call(viewer, memory_tools.memory_search, project=PROJECT, query="service layering")
    assert "error" not in res
    res = _call(viewer, memory_tools.memory_save, project=PROJECT, category="decision",
                content="Viewer should not be able to save this durable fact.")
    assert "Forbidden" in res.get("error", "")
    res = _call(viewer, memory_tools.memory_update, memory_id=mid, content="changed by viewer attempt")
    assert "Forbidden" in res.get("error", "")
    res = _call(viewer, memory_tools.memory_delete, memory_id=mid)
    assert "Forbidden" in res.get("error", "")
    assert db.get(mid) is not None


def test_editor_can_write_but_not_delete(db, admin_token):
    mid = _seed(db, admin_token)
    editor, _ = _member(db, "rbac-editor", "write")
    res = _call(editor, memory_tools.memory_save, project=PROJECT, category="decision",
                content="Editors may save durable decisions about caching.")
    assert "error" not in res, res
    res = _call(editor, memory_tools.memory_delete, memory_id=mid)
    assert "Forbidden" in res.get("error", "")
    res = _call(editor, module_tools.module_save, project=PROJECT, slug="rbac-mod",
                title="RBAC module", category=_module_category(), stack=_module_stack(),
                description="module by editor")
    assert "error" not in res, res
    res = _call(editor, module_tools.module_delete, module_id=int(res["id"]))
    assert "Forbidden" in res.get("error", "")


def test_project_admin_can_delete(db, admin_token):
    mid = _seed(db, admin_token)
    padmin, _ = _member(db, "rbac-padmin", "admin")
    res = _call(padmin, memory_tools.memory_delete, memory_id=mid)
    assert "error" not in res, res


def test_non_member_denied_in_both_modes(db, admin_token, monkeypatch):
    _seed(db, admin_token)
    outsider, _ = db.create_user("rbac-outsider", projects=["OtherProj"])
    for mode in ("enforce", "shadow"):
        monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", mode)
        res = _call(outsider, memory_tools.memory_search, project=PROJECT, query="layering")
        assert "Forbidden" in res.get("error", ""), mode


def test_shadow_mode_logs_would_deny_and_allows(db, admin_token, monkeypatch):
    _seed(db, admin_token)
    viewer, _ = _member(db, "rbac-shadow", "read")
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "shadow")
    rbac.set_audit_sink(db.write_audit)
    try:
        res = _call(viewer, memory_tools.memory_save, project=PROJECT, category="decision",
                    content="Shadow mode lets this through but records it.")
        assert "error" not in res, res
    finally:
        rbac.set_audit_sink(None)
    rows = db.list_audit(action="rbac.would_deny", username="rbac-shadow")
    assert rows and rows[0]["target_id"] == "memory.write"
    assert rows[0]["project"] == PROJECT


def test_db_layer_enforces_without_tool_context(db, admin_token):
    mid = _seed(db, admin_token)
    viewer, _ = _member(db, "rbac-dbviewer", "read")
    with pytest.raises(ForbiddenError):
        db.save(PROJECT, "decision", "Direct DB write by a viewer is refused.", user=viewer)
    with pytest.raises(ForbiddenError):
        db.delete(mid, user=viewer)


# --- HTTP ---------------------------------------------------------------


def test_http_viewer_cannot_save_or_delete(client, db, admin_token):
    mid = _seed(db, admin_token)
    _viewer, vtok = _member(db, "rbac-http-viewer", "read")
    r = client.get("/api/search", params={"project": PROJECT, "q": "layering"}, headers=_bearer(vtok))
    assert r.status_code == 200
    r = client.post("/api/save", json={"project": PROJECT, "category": "decision",
                                       "content": "viewer http save attempt for rbac"},
                    headers=_bearer(vtok))
    assert r.status_code == 403
    r = client.delete(f"/api/memory/{mid}", headers=_bearer(vtok))
    assert r.status_code == 403


def test_http_editor_delete_denied_project_admin_allowed(client, db, admin_token):
    mid = _seed(db, admin_token)
    _e, etok = _member(db, "rbac-http-editor", "write")
    _a, atok = _member(db, "rbac-http-padmin", "admin")
    assert client.delete(f"/api/memory/{mid}", headers=_bearer(etok)).status_code == 403
    assert client.delete(f"/api/memory/{mid}", headers=_bearer(atok)).status_code == 200


# --- service accounts ---------------------------------------------------


def test_service_account_api_only_capped_and_expiring(client, db, admin_token):
    _seed(db, admin_token)
    bot, btok = db.create_user("rbac-bot", role="service", projects=[PROJECT], project_scope="admin")
    assert db.user_project_scopes(bot.id)[PROJECT] == "write"
    with db.connect() as conn:
        row = conn.execute(
            "SELECT token_expires_at > NOW() + INTERVAL '89 days' AS ok, "
            "token_expires_at < NOW() + INTERVAL '91 days' AS ok2 FROM users WHERE id = %s",
            (bot.id,),
        ).fetchone()
    assert row["ok"] and row["ok2"]
    r = client.get("/api/search", params={"project": PROJECT, "q": "layering"}, headers=_bearer(btok))
    assert r.status_code == 200
    r = client.get("/memories", headers={**_bearer(btok), "accept": "text/html"})
    assert r.status_code == 403
    r = client.post("/login", data={"token": btok}, follow_redirects=False)
    assert r.status_code == 303 and "error" in r.headers["location"]
    # cookie use is refused too
    client.cookies.set("centralbrain_token", btok)
    assert client.get("/api/search", params={"project": PROJECT, "q": "x"}).status_code == 403
    client.cookies.clear()
    # bots cannot delete even if someone tries to grant project admin
    db.assign_project(bot.id, PROJECT, "admin")
    assert db.user_project_scopes(bot.id)[PROJECT] == "write"


def test_existing_human_tokens_still_have_no_expiry(db):
    user, _ = db.create_user("rbac-human")
    with db.connect() as conn:
        row = conn.execute("SELECT token_expires_at FROM users WHERE id = %s", (user.id,)).fetchone()
    assert row["token_expires_at"] is None
    db.regenerate_token(user.id)
    with db.connect() as conn:
        row = conn.execute("SELECT token_expires_at FROM users WHERE id = %s", (user.id,)).fetchone()
    assert row["token_expires_at"] is None


# --- org admin / super_admin guards -------------------------------------


def test_org_admin_manages_users_but_not_super_admins(client, db, admin_token):
    admin = _admin(db, admin_token)
    org, otok = db.create_user("rbac-orgadmin", role="admin")
    h = {**_bearer(otok), "accept": "text/html"}
    assert client.get("/users", headers=h).status_code == 200
    assert client.get(f"/users/{admin.id}", headers=h).status_code == 403
    member, _ = db.create_user("rbac-managed")
    assert client.get(f"/users/{member.id}", headers=h).status_code == 200
    r = client.post(f"/users/{member.id}/role", data={"role": "super_admin"}, headers=h,
                    follow_redirects=False)
    assert r.status_code == 403
    r = client.post(f"/users/{member.id}/role", data={"role": "service"}, headers=h,
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.get_user_by_id(member.id).role == "service"
    r = client.post(f"/users/{admin.id}/regen", headers=h, follow_redirects=False)
    assert r.status_code == 403
    # no implicit data access and no ops
    assert client.get("/api/search", params={"project": "Acme", "q": "x"},
                      headers=_bearer(otok)).status_code == 403
    assert client.get("/api/admin/reprocess", headers=_bearer(otok)).status_code == 403
    assert client.get("/api/audit", headers=_bearer(otok)).status_code == 200


def test_last_super_admin_cannot_be_demoted(db, admin_token):
    admin = _admin(db, admin_token)
    with pytest.raises(ValueError, match="last active super_admin"):
        db.set_user_role(admin.id, "user")
    org, _ = db.create_user("rbac-org2", role="admin")
    with pytest.raises(ForbiddenError):
        db.set_user_role(admin.id, "user", actor=org)


def test_project_admin_manages_members_only_for_own_project(client, db, admin_token):
    _seed(db, admin_token)
    db.ensure_project("OtherRbac")
    _pa, patok = _member(db, "rbac-pa-members", "admin")
    newbie, _ = db.create_user("rbac-newbie")
    org, _ = db.create_user("rbac-org3", role="admin")
    project = db.get_project_by_name(PROJECT)
    other = db.get_project_by_name("OtherRbac")
    h = {**_bearer(patok), "accept": "text/html"}
    r = client.post(f"/projects/{project.id}/assign-user",
                    data={"username": newbie.username, "scope": "read"}, headers=h,
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.user_project_scopes(newbie.id)[PROJECT] == "read"
    r = client.post(f"/projects/{project.id}/assign-user",
                    data={"username": org.username, "scope": "read"}, headers=h,
                    follow_redirects=False)
    assert r.status_code == 403
    r = client.post(f"/projects/{other.id}/assign-user",
                    data={"username": newbie.username, "scope": "read"}, headers=h,
                    follow_redirects=False)
    assert r.status_code == 403
    r = client.get(f"/api/projects/{project.id}/members", headers=_bearer(patok))
    assert r.status_code == 200
    assert {m["username"] for m in r.json()["members"]} >= {"rbac-pa-members", "rbac-newbie"}
    r = client.post(f"/projects/{project.id}/members/remove", data={"username": newbie.username},
                    headers=h, follow_redirects=False)
    assert r.status_code == 303
    assert PROJECT not in db.user_project_scopes(newbie.id)
    # own-project audit visible, global audit not
    assert client.get("/api/audit", params={"project": PROJECT}, headers=_bearer(patok)).status_code == 200
    assert client.get("/api/audit", headers=_bearer(patok)).status_code == 403
    assert client.get("/api/audit", params={"project": PROJECT},
                      headers=_bearer(_member(db, "rbac-ed-audit", "write")[1])).status_code == 403


def test_existing_profile_never_denied(db, admin_token):
    """2.0 users (super_admin + members with admin scope) keep every action."""
    mid = _seed(db, admin_token)
    legacy, _ = db.create_user("rbac-legacy", projects=[PROJECT])  # default scope admin
    assert db.project_scope(legacy, PROJECT) == "admin"
    for fn, kwargs in (
        (memory_tools.memory_search, {"project": PROJECT, "query": "layering"}),
        (memory_tools.memory_save, {"project": PROJECT, "category": "decision",
                                    "content": "Legacy member can still save decisions."}),
        (memory_tools.memory_delete, {"memory_id": mid}),
    ):
        res = _call(legacy, fn, **kwargs)
        assert "error" not in res, (fn.__name__, res)
