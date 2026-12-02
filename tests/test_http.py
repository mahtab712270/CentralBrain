"""HTTP auth, Bootstrap CRUD UI, multi-user, and MCP tool tests."""

from __future__ import annotations

import json
import re

import pytest
from central_brain.auth import COOKIE_NAME, reset_current_user, set_current_user
from central_brain.db.database import Database
from central_brain.server import configure, create_app, mcp
from starlette.testclient import TestClient


@pytest.fixture()
def app(db):
    return create_app(db=db)


@pytest.fixture()
def client(app):
    with TestClient(app) as ac:
        yield ac


def test_login_has_no_navbar(client: TestClient):
    page = client.get("/login")
    assert page.status_code == 200
    assert 'id="accordionSidebar"' not in page.text
    assert "topbar" not in page.text
    assert "Memories" not in page.text or 'href="/memories"' not in page.text
    assert 'href="/users"' not in page.text
    assert "bootstrap" in page.text.lower()
    assert "bg-auth" in page.text
    assert "/static/css/sb-admin-2.css" in page.text


def test_unauthorized_api(client: TestClient):
    resp = client.get("/api/context", params={"project": "Acme"})
    assert resp.status_code == 401


def test_admin_login_shows_navbar(client: TestClient, admin_token: str):
    client.post("/login", data={"token": admin_token}, follow_redirects=False)
    page = client.get("/memories")
    assert page.status_code == 200
    assert 'id="accordionSidebar"' in page.text
    assert "topbar" in page.text
    assert 'href="/users"' in page.text
    assert "/static/css/sb-admin-2.css" in page.text


def test_static_sb_admin_assets(client: TestClient):
    css = client.get("/static/css/sb-admin-2.css")
    assert css.status_code == 200
    assert b"sidebar" in css.content
    js = client.get("/static/js/sb-admin-2.js")
    assert js.status_code == 200
    assert b"sidebarToggle" in js.content


def test_login_cookie_not_secure_by_default(client: TestClient, admin_token: str):
    resp = client.post("/login", data={"token": admin_token}, follow_redirects=False)
    assert resp.status_code == 303
    cookie = resp.headers.get("set-cookie", "")
    assert COOKIE_NAME in cookie
    assert "Secure" not in cookie


def test_login_cookie_secure_when_env_set(
    monkeypatch, db: Database, admin_token: str
):
    monkeypatch.setenv("CENTRALBRAIN_COOKIE_SECURE", "1")
    app = create_app(db=db)
    # HTTPS base so the client stores/sends Secure cookies
    with TestClient(app, base_url="https://testserver") as client:
        resp = client.post(
            "/login", data={"token": admin_token}, follow_redirects=False
        )
        assert resp.status_code == 303
        cookie = resp.headers.get("set-cookie", "")
        assert COOKIE_NAME in cookie
        assert "Secure" in cookie
        logout = client.get("/logout", follow_redirects=False)
        assert logout.status_code == 303
        clear = logout.headers.get("set-cookie", "")
        assert COOKIE_NAME in clear
        assert "Secure" in clear


def test_create_user_with_profile_and_token(
    client: TestClient, admin_token: str, db: Database
):
    headers = {"Authorization": f"Bearer {admin_token}"}
    create = client.post(
        "/users/new",
        headers=headers,
        data={
            "username": "alice",
            "display_name": "Alice Example",
            "email": "alice@example.com",
            "notes": "Frontend lead",
            "projects": "Acme",
        },
    )
    assert create.status_code == 200
    assert "alice" in create.text
    match = re.search(r'id="token"[^>]*>([^<]+)<', create.text)
    assert match, create.text[:800]
    user_token = match.group(1).strip()

    user = db.get_user_by_username("alice")
    assert user is not None
    assert user.display_name == "Alice Example"
    assert user.email == "alice@example.com"
    assert user.notes == "Frontend lead"

    uh = {"Authorization": f"Bearer {user_token}"}
    save = client.post(
        "/api/save",
        headers=uh,
        json={
            "project": "Acme",
            "category": "architecture",
            "content": "Acme ERP uses layered services.",
            "importance": 5,
            "source": "developer_confirmed",
        },
    )
    assert save.status_code == 201
    assert client.get("/api/context", headers=uh, params={"project": "Other"}).status_code == 403

    # Profile update
    upd = client.post(
        f"/users/{user.id}/update",
        headers=headers,
        data={
            "display_name": "Alice Updated",
            "email": "alice2@example.com",
            "notes": "Updated notes",
        },
        follow_redirects=False,
    )
    assert upd.status_code == 303
    refreshed = db.get_user_by_id(user.id)
    assert refreshed is not None
    assert refreshed.display_name == "Alice Updated"


def test_memories_index_crud(client: TestClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = client.post(
        "/memories/new",
        headers=headers,
        data={
            "project": "Acme",
            "category": "database",
            "importance": "4",
            "source": "project_file",
            "status": "active",
            "content": "Primary store is SQL Server 2019",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    loc = created.headers["location"]
    mid = int(loc.split("/memories/")[1].split("?")[0])

    index = client.get("/memories", headers=headers, params={"project": "Acme"})
    assert index.status_code == 200
    assert 'id="memories-table"' in index.text
    assert "/api/memories/datatable" in index.text

    show = client.get(f"/memories/{mid}", headers=headers)
    assert show.status_code == 200
    assert "SQL Server 2019" in show.text


def test_memory_relationship_links_open_new_tab(
    client: TestClient, admin_token: str, db
):
    headers = {"Authorization": f"Bearer {admin_token}"}
    admin = db.get_user_by_token(admin_token)
    a = db.save(
        project="RelUI",
        category="architecture",
        content="Source memory for relationship UI.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project="RelUI",
        category="architecture",
        content="Target memory opened from relationship row.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    db.create_memory_link(
        from_memory_id=a.id,
        to_memory_id=b.id,
        relationship="supports",
        confidence=0.95,
        source="developer_confirmed",
        user=admin,
    )
    show = client.get(f"/memories/{a.id}", headers=headers)
    assert show.status_code == 200
    assert 'class="mem-rel-item"' in show.text
    assert f'href="/memories/{b.id}"' in show.text
    assert 'target="_blank"' in show.text
    assert "noopener noreferrer" in show.text


def test_memories_datatable_ssp(client: TestClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    saved = client.post(
        "/api/save",
        headers=headers,
        json={
            "project": "Acme",
            "category": "database",
            "content": "DataTables SSP memory row",
            "importance": 3,
            "source": "project_file",
        },
    ).json()
    mid = saved["id"]
    resp = client.get(
        "/api/memories/datatable",
        headers=headers,
        params={
            "draw": 3,
            "start": 0,
            "length": 25,
            "search[value]": "DataTables SSP",
            "order[0][column]": 0,
            "order[0][dir]": "desc",
            "columns[0][data]": "id",
            "project": "Acme",
            "status": "active",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["draw"] == 3
    assert body["recordsTotal"] >= 1
    assert body["recordsFiltered"] >= 1
    assert isinstance(body["data"], list)
    assert any(row["id"] == mid for row in body["data"])
    row = next(r for r in body["data"] if r["id"] == mid)
    assert "DataTables SSP" in row["content"]
    assert "View" in row["actions"]
    assert "Edit" in row["actions"]


def test_modules_datatable_ssp(client: TestClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = client.post(
        "/api/modules",
        headers=headers,
        json={
            "project": "Acme",
            "slug": "dt-ssp-pack",
            "title": "DataTables SSP Module",
            "category": "other",
            "stack": "mixed",
            "description": "SSP test pack",
        },
    )
    assert created.status_code == 201
    mid = created.json()["id"]
    page = client.get("/modules", headers=headers)
    assert page.status_code == 200
    assert 'id="modules-table"' in page.text
    assert "/api/modules/datatable" in page.text
    resp = client.get(
        "/api/modules/datatable",
        headers=headers,
        params={
            "draw": 2,
            "start": 0,
            "length": 25,
            "search[value]": "DataTables SSP Module",
            "order[0][column]": 0,
            "order[0][dir]": "desc",
            "columns[0][data]": "id",
            "project": "Acme",
            "status": "active",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["draw"] == 2
    assert body["recordsTotal"] >= 1
    assert body["recordsFiltered"] >= 1
    assert any(row["id"] == mid for row in body["data"])
    row = next(r for r in body["data"] if r["id"] == mid)
    assert "DataTables SSP Module" in row["title"]
    assert "View" in row["actions"]


def test_regen_invalidates_old_token(client: TestClient, admin_token: str, db: Database):
    headers = {"Authorization": f"Bearer {admin_token}"}
    user, old_token = db.create_user("carol", projects=["Acme"])
    regen = client.post(f"/users/{user.id}/regen", headers=headers)
    assert regen.status_code == 200
    assert client.get(
        "/api/context",
        headers={"Authorization": f"Bearer {old_token}"},
        params={"project": "Acme"},
    ).status_code == 401


def test_legacy_admin_redirect(client: TestClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = client.get("/admin", headers=headers, follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/users"


def test_api_search_update_supersede_delete(client: TestClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    saved = client.post(
        "/api/save",
        headers=headers,
        json={
            "project": "Acme",
            "category": "database",
            "content": "Primary store is SQL Server 2019",
            "importance": 4,
            "source": "project_file",
        },
    ).json()
    mid = saved["id"]
    assert client.get(
        "/api/search",
        headers=headers,
        params={"q": "SQL Server", "project": "Acme"},
    ).status_code == 200
    assert client.patch(
        f"/api/memory/{mid}", headers=headers, json={"importance": 5}
    ).json()["importance"] == 5
    new_id = client.post(
        f"/api/memory/{mid}/supersede",
        headers=headers,
        json={"replacement_content": "Primary store is SQL Server 2022"},
    ).json()["new"]["id"]
    assert client.delete(f"/api/memory/{new_id}", headers=headers).status_code == 200


def test_search_q_parameter_is_html_escaped(client: TestClient, admin_token: str):
    """Reflected-XSS PoC on /search must not reflect raw script tags (false-positive lock)."""
    headers = {"Authorization": f"Bearer {admin_token}"}
    payload = "<script>alert(1)</script>"
    resp = client.get("/search", headers=headers, params={"q": payload})
    assert resp.status_code == 200
    body = resp.text
    assert "&lt;script&gt;" in body
    assert "<script>alert(1)</script>" not in body
    assert "Results for" not in body  # alleged evidence markup does not exist


@pytest.mark.asyncio
async def test_mcp_tools_registered():
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names >= {
        "memory_context",
        "memory_prune",
        "memory_search",
        "memory_save",
        "memory_update",
        "memory_supersede",
        "memory_delete",
        "module_list",
        "module_search",
        "module_get",
        "module_save",
        "module_update",
        "module_file_save",
        "module_file_delete",
        "module_delete",
        "search_engine",
    }


def test_modules_ui_and_api(client: TestClient, admin_token: str):
    headers = {"Authorization": f"Bearer {admin_token}"}
    client.post("/login", data={"token": admin_token}, follow_redirects=False)
    page = client.get("/modules")
    assert page.status_code == 200
    assert "Modules" in page.text
    assert 'href="/modules"' in page.text

    created = client.post(
        "/api/modules",
        headers=headers,
        json={
            "project": "Acme",
            "slug": "jwt-auth",
            "title": "JWT Auth",
            "category": "auth",
            "stack": "csharp",
            "description": "Auth pack",
            "incorporate_notes": "Wire DI in Program.cs",
        },
    )
    assert created.status_code == 201
    mid = created.json()["id"]

    file_resp = client.post(
        f"/api/modules/{mid}/files",
        headers=headers,
        json={
            "path": "src/Auth/JwtService.cs",
            "kind": "code",
            "content": "public class JwtService {}",
        },
    )
    assert file_resp.status_code == 201
    fid = file_resp.json()["id"]

    got = client.get(f"/api/modules/{mid}", headers=headers)
    assert got.status_code == 200
    assert len(got.json()["files"]) == 1

    file_get = client.get(f"/api/modules/{mid}/files/{fid}", headers=headers)
    assert file_get.status_code == 200
    assert file_get.json()["file"]["path"] == "src/Auth/JwtService.cs"
    assert "JwtService" in file_get.json()["file"]["content"]

    download = client.get(f"/modules/{mid}/files/{fid}/download")
    assert download.status_code == 200
    assert "attachment" in download.headers.get("content-disposition", "")
    assert "JwtService.cs" in download.headers.get("content-disposition", "")
    assert download.content == b"public class JwtService {}"

    export = client.get(f"/api/modules/{mid}/export", headers=headers)
    assert export.status_code == 200
    assert export.json()["slug"] == "jwt-auth"

    zip_resp = client.get(f"/modules/{mid}/export")
    assert zip_resp.status_code == 200
    assert zip_resp.headers["content-type"].startswith("application/zip")
    assert zip_resp.content[:2] == b"PK"

    show = client.get(f"/modules/{mid}")
    assert show.status_code == 200
    assert "JwtService" in show.text or "jwt-auth" in show.text
    assert "Details" in show.text
    assert f"/modules/{mid}/files/{fid}/download" in show.text
    assert 'id="moduleFileModal"' in show.text
    assert "data-module-file-id" in show.text


@pytest.mark.asyncio
async def test_mcp_tool_functions(db: Database, admin_token: str):
    from central_brain.server import (
        memory_context,
        memory_delete,
        memory_save,
        memory_search,
        memory_supersede,
        memory_update,
        module_file_save,
        module_get,
        module_list,
        module_save,
    )

    configure(db=db)
    admin = db.get_user_by_token(admin_token)
    assert admin is not None
    token = set_current_user(admin)
    try:
        saved = json.loads(
            memory_save(
                project="Acme",
                category="convention",
                content="C# services use dependency injection",
                importance=4,
                source="developer_confirmed",
            )
        )
        assert "id" in saved
        assert json.loads(memory_context("Acme"))["memories"]
        assert json.loads(memory_search("dependency injection", project="Acme"))[
            "memories"
        ]
        assert json.loads(memory_update(saved["id"], importance="5"))["importance"] == 5
        result = json.loads(
            memory_supersede(saved["id"], "All C# hosts use Microsoft.Extensions.DI")
        )
        assert result["old"]["status"] == "superseded"
        assert json.loads(memory_delete(result["new"]["id"]))["deleted"] == result["new"]["id"]

        mod = json.loads(
            module_save(
                project="Acme",
                slug="di-helpers",
                title="DI Helpers",
                category="api",
                stack="csharp",
                incorporate_notes="Add to Services collection",
            )
        )
        assert mod["id"]
        json.loads(
            module_file_save(
                mod["id"],
                path="Helpers/Di.cs",
                content="static class Di {}",
                kind="code",
            )
        )
        listed = json.loads(module_list("Acme"))
        assert any(m["id"] == mod["id"] for m in listed["modules"])
        full = json.loads(module_get(mod["id"]))
        assert len(full["files"]) == 1
    finally:
        reset_current_user(token)
