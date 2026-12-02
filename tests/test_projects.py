"""Project CRUD tests."""

from __future__ import annotations

import pytest
from central_brain.db.database import Database
from central_brain.server import create_app
from starlette.testclient import TestClient


@pytest.fixture()
def admin_token() -> str:
    return "admin-token-projects-xyz"


@pytest.fixture()
def client(db):
    with TestClient(create_app(db=db)) as ac:
        yield ac


def test_create_list_update_delete_project(db: Database):
    p = db.create_project("Acme", description="ERP", notes="main")
    assert p.name == "Acme"
    assert db.get_project_by_name("Acme") is not None
    listed = db.list_projects()
    assert any(x["name"] == "Acme" for x in listed)

    updated = db.update_project(p.id, description="ERP v2", notes="", new_name="Acme")
    assert updated.description == "ERP v2"

    assert db.delete_project(p.id) is True
    assert db.get_project(p.id) is None


def test_delete_blocked_when_memories_exist(db: Database):
    p = db.create_project("Acme")
    admin = db.get_user_by_username("admin")
    assert admin is not None
    db.save("Acme", "architecture", "Layered services", 5, user=admin)
    with pytest.raises(ValueError):
        db.delete_project(p.id)


def test_rename_updates_memories_and_assignments(db: Database):
    p = db.create_project("OldName")
    user, _ = db.create_user("alice", projects=["OldName"])
    admin = db.get_user_by_username("admin")
    assert admin is not None
    mem = db.save("OldName", "api", "Legacy endpoint map", 3, user=admin)
    db.update_project(p.id, description="", notes="", new_name="NewName")
    assert db.get(mem.id).project == "NewName"
    assert "NewName" in db.list_user_projects(user.id)
    assert "OldName" not in db.list_user_projects(user.id)


def test_projects_ui_crud(client: TestClient, admin_token: str, db: Database):
    headers = {"Authorization": f"Bearer {admin_token}"}
    created = client.post(
        "/projects/new",
        headers=headers,
        data={"name": "Acme", "description": "ERP", "notes": "core"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    pid = int(created.headers["location"].split("/projects/")[1].split("?")[0])

    index = client.get("/projects", headers=headers)
    assert index.status_code == 200
    assert "Acme" in index.text

    show = client.get(f"/projects/{pid}", headers=headers)
    assert show.status_code == 200
    assert "ERP" in show.text

    # Regular user only sees assigned
    _, tok = db.create_user("bob", projects=["Acme"])
    bob_h = {"Authorization": f"Bearer {tok}"}
    bob_index = client.get("/projects", headers=bob_h)
    assert bob_index.status_code == 200
    assert "Acme" in bob_index.text
    assert "New project" not in bob_index.text

    # Create other project admin-only visible
    other = db.create_project("Secret")
    bob_secret = client.get(f"/projects/{other.id}", headers=bob_h)
    assert bob_secret.status_code == 403
