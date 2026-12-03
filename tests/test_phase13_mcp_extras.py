"""Phase 13.4: MCP resources, prompts and long jobs as tasks (stateless HTTP)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from central_brain import rbac
from central_brain.auth import reset_current_user, set_current_user
from central_brain.runtime import tasks
from central_brain.tools import mcp_extras
from central_brain.tools.runtime import mcp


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


def _as(user, fn, *a, **kw):
    ctx = set_current_user(user)
    try:
        return fn(*a, **kw)
    finally:
        reset_current_user(ctx)


def _read(user, uri):
    async def go():
        return [c.content for c in await mcp.read_resource(uri)]

    return _as(user, lambda: asyncio.run(go()))


@pytest.fixture()
def org(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    db.create_project("Studio")
    arch = db.save("Acme", "architecture", "Acme is an ASP.NET MVC 5 app on SQL Server with EF6 EDMX.",
                   user=admin, source="developer_confirmed")
    dec = db.save("Acme", "decision", "Acme keeps stored procedures for reporting queries.",
                  user=admin, source="developer_confirmed")
    reader, rtok = db.create_user("mx-reader", role="user")
    db.assign_project(reader.id, "Acme", "read")
    outsider, _ = db.create_user("mx-out", role="user")
    db.assign_project(outsider.id, "Studio", "write")
    return {"admin": admin, "reader": db.get_user_by_id(reader.id), "out": db.get_user_by_id(outsider.id),
            "arch": arch, "dec": dec, "rtok": rtok, "admin_tok": admin_token}


def test_resources_and_prompts_are_listed():
    templates = {t.uriTemplate for t in asyncio.run(mcp.list_resource_templates())}
    assert {"project://{project}/context", "project://{project}/architecture", "project://{project}/active-decisions",
            "memory://{memory_id}", "code://{ref}"} <= templates
    prompts = {p.name for p in asyncio.run(mcp.list_prompts())}
    assert {"project-bootstrap", "architecture-review", "debug-with-memory", "prepare-change-plan"} <= prompts


def test_resources_respect_acl(db, org):
    text = _read(org["reader"], "project://Acme/architecture")[0]
    assert f"[M-{org['arch'].id}]" in text and "MVC 5" in text
    assert f"[M-{org['dec'].id}]" in _read(org["reader"], "project://Acme/active-decisions")[0]
    ctx = json.loads(_read(org["reader"], "project://Acme/context")[0])
    assert ctx["project"] == "Acme"
    mem = json.loads(_read(org["reader"], f"memory://{org['arch'].id}")[0])
    assert mem["id"] == org["arch"].id
    for uri in ("project://Acme/architecture", f"memory://{org['arch'].id}", "project://Acme/context"):
        with pytest.raises(Exception) as exc:
            _read(org["out"], uri)
        assert "not found" in str(exc.value)
        assert "MVC 5" not in str(exc.value)


def test_prompts_contain_no_memory_content(org):
    async def go():
        return await mcp.get_prompt("project-bootstrap", {"project": "Acme"})

    res = _as(org["reader"], lambda: asyncio.run(go()))
    text = " ".join(m.content.text for m in res.messages)
    assert "project://Acme/context" in text and "MVC 5" not in text and "[M-<id>]" in text


def _wait(db, tid, user, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        t = tasks.get(db, tid, user=user)
        if t["status"] in tasks.FINAL:
            return t
        time.sleep(0.2)
    raise AssertionError("task did not finish")


def test_task_lifecycle_and_acl(db, org):
    out = json.loads(_as(org["admin"], mcp_extras.task_start, kind="pii_report", project="Acme"))
    tid = out["task_id"]
    assert out["status"] == "queued" and "task_get" in out["poll"]
    done = _wait(db, tid, org["admin"])
    assert done["status"] == "succeeded", done
    assert "summary" in done["result"]
    # Outsider cannot see it; reader cannot start a pii_report (needs conflict.resolve).
    with pytest.raises(KeyError):
        tasks.get(db, tid, user=org["out"])
    denied = json.loads(_as(org["reader"], mcp_extras.task_start, kind="pii_report", project="Acme"))
    assert "error" in json.dumps(denied).lower()
    bad = json.loads(_as(org["admin"], mcp_extras.task_start, kind="drop_everything", project="Acme"))
    assert "unknown" in json.dumps(bad).lower()
    listed = json.loads(_as(org["admin"], mcp_extras.task_list, project="Acme"))
    assert any(t["task_id"] == tid for t in listed["tasks"])


def test_cancel_and_interrupted(db, org, monkeypatch):
    import threading

    gate = threading.Event()

    def slow(ctx):
        for i in range(50):
            ctx.check_cancel()
            ctx.progress(i, 50)
            gate.wait(0.05)
        return {"n": 50}

    tasks.register(tasks.Kind("slow_test", "memory.read", slow, "test"))
    try:
        t = tasks.start(db, "slow_test", user=org["reader"], project="Acme")
        tasks.cancel(db, t["task_id"], user=org["reader"])
        done = _wait(db, t["task_id"], org["reader"])
        assert done["status"] == "cancelled"
        # A queued/running row left by a crash becomes "interrupted" at startup. Use a fresh row
        # (no worker thread behind it) so the cancelled worker cannot race the assertion.
        from central_brain.db.util import utc_now

        now = utc_now()
        payload = json.dumps({"project": "Acme", "created_by": int(org["reader"].id), "params": {}})
        with db.connect() as conn:
            crashed = int(db._insert_returning_id(
                conn,
                "INSERT INTO runtime_jobs (name, status, payload, result, error, created_at, updated_at) "
                "VALUES (%s, 'running', %s::jsonb, '{}'::jsonb, '', %s, %s)",
                (tasks.PREFIX + "slow_test", payload, now, now),
            ))
            conn.commit()
        assert tasks.mark_interrupted(db) >= 1
        assert tasks.get(db, crashed, user=org["reader"])["status"] == "interrupted"
    finally:
        tasks.KINDS.pop("slow_test", None)


def test_task_rest(db, org):
    from central_brain.server import create_app
    from starlette.testclient import TestClient

    with TestClient(create_app(db=db)) as client:
        h = {"Authorization": f"Bearer {org['admin_tok']}"}
        r = client.post("/api/tasks", json={"kind": "pii_report", "project": "Acme"}, headers=h)
        assert r.status_code == 202, r.text
        tid = r.json()["task_id"]
        _wait(db, tid, org["admin"])
        assert client.get(f"/api/tasks/{tid}", headers=h).json()["status"] == "succeeded"
        assert any(t["task_id"] == tid for t in client.get("/api/tasks", headers=h).json()["tasks"])
        rh = {"Authorization": f"Bearer {org['rtok']}"}
        assert client.get(f"/api/tasks/{tid}", headers=rh).status_code == 404
        assert client.post("/api/tasks", json={"kind": "pii_report", "project": "Acme"}, headers=rh).status_code == 403
        assert client.get("/api/tasks").status_code == 401


def test_mcp_http_stateless_resources(db, org):
    """resources/prompts over the real /mcp endpoint, no session id (stateless HTTP)."""
    from central_brain.server import create_app
    from starlette.testclient import TestClient

    hdr = {"Authorization": f"Bearer {org['rtok']}", "Accept": "application/json, text/event-stream",
           "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}

    def rpc(client, method, params=None, i=1):
        r = client.post("/mcp/", json={"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}},
                        headers=hdr)
        assert r.status_code == 200, r.text
        assert "mcp-session-id" not in {k.lower() for k in r.headers}
        return r.json()

    with TestClient(create_app(db=db), base_url="http://127.0.0.1:8765") as client:
        init = rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "t", "version": "1"}})
        caps = init["result"]["capabilities"]
        assert "resources" in caps and "prompts" in caps
        tpl = rpc(client, "resources/templates/list", i=2)["result"]["resourceTemplates"]
        assert any(t["uriTemplate"] == "project://{project}/architecture" for t in tpl)
        got = rpc(client, "resources/read", {"uri": "project://Acme/architecture"}, i=3)["result"]["contents"][0]
        assert f"[M-{org['arch'].id}]" in got["text"]
        prompts = rpc(client, "prompts/list", i=4)["result"]["prompts"]
        assert {p["name"] for p in prompts} >= {"project-bootstrap", "prepare-change-plan"}
