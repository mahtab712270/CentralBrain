"""Database-level tests for feature modules."""

from __future__ import annotations

import pytest
from central_brain.db.database import Database
from central_brain.models import ForbiddenError, User, ValidationError


def _admin(db: Database) -> User:
    users = db.list_users()
    assert users
    user = db.get_user_by_id(users[0]["id"])
    assert user is not None
    return user


def test_save_get_list_module(db: Database):
    admin = _admin(db)
    mod = db.save_module(
        project="Acme",
        slug="jwt-auth",
        title="JWT Auth",
        category="auth",
        stack="csharp",
        description="JWT middleware pack",
        incorporate_notes="Register services in Program.cs",
        user=admin,
    )
    assert mod.id > 0
    assert mod.slug == "jwt-auth"
    assert mod.file_count == 0
    fetched = db.get_module(mod.id)
    assert fetched is not None
    assert fetched.title == "JWT Auth"
    listed = db.list_modules(admin, project="Acme")
    assert any(m.id == mod.id for m in listed)


def test_module_file_crud_and_export(db: Database):
    admin = _admin(db)
    mod = db.save_module(
        "Acme", "jwt-auth", "JWT Auth", "auth", "csharp", user=admin
    )
    f1 = db.save_module_file(
        mod.id,
        path="src/Auth/JwtService.cs",
        kind="code",
        content="public class JwtService {}",
        user=admin,
    )
    assert f1.id > 0
    # Replace same path
    f2 = db.save_module_file(
        mod.id,
        path="src/Auth/JwtService.cs",
        kind="code",
        content="public class JwtService { /* v2 */ }",
        user=admin,
    )
    assert f2.id == f1.id
    db.save_module_file(
        mod.id,
        path="docs/README.md",
        kind="docs",
        content="# JWT Auth module",
        user=admin,
    )
    export = db.get_module_export(mod.id, user=admin)
    assert export["file_count"] == 2
    assert len(export["files"]) == 2
    paths = {f["path"] for f in export["files"]}
    assert paths == {"src/Auth/JwtService.cs", "docs/README.md"}
    assert db.delete_module_file(f2.id, user=admin) is True
    assert len(db.list_module_files(mod.id)) == 1


def test_module_path_rejection(db: Database):
    admin = _admin(db)
    mod = db.save_module(
        "Acme", "bad-paths", "Bad", "other", "other", user=admin
    )
    with pytest.raises(ValidationError):
        db.save_module_file(mod.id, "../secret.txt", "code", "x", user=admin)
    with pytest.raises(ValidationError):
        db.save_module_file(mod.id, "/etc/passwd", "code", "x", user=admin)
    with pytest.raises(ValidationError):
        db.save_module_file(mod.id, "C:/Windows/x", "code", "x", user=admin)


def test_module_file_rejects_oversize(db: Database, monkeypatch: pytest.MonkeyPatch):
    import central_brain.models as models

    monkeypatch.setattr(models, "MODULE_FILE_MAX_BYTES", 16)
    admin = _admin(db)
    mod = db.save_module(
        "Acme", "oversize", "Oversize", "other", "other", user=admin
    )
    with pytest.raises(ValidationError, match="at most"):
        db.save_module_file(mod.id, "big.txt", "docs", "x" * 17, user=admin)


def test_module_secret_rejection(db: Database):
    admin = _admin(db)
    mod = db.save_module(
        "Acme", "secrets", "Secrets", "other", "other", user=admin
    )
    with pytest.raises(ValidationError):
        db.save_module_file(
            mod.id,
            "config.env",
            "config",
            "API_KEY=sk-super-secret-value",
            user=admin,
        )


def test_module_fts_finds_file_content(db: Database):
    admin = _admin(db)
    mod = db.save_module(
        "Acme", "order-sync", "Order Sync", "api", "csharp", user=admin
    )
    db.save_module_file(
        mod.id,
        "src/Sync/OrderSync.cs",
        "code",
        "class OrderSync { /* NullReference fixed */ }",
        user=admin,
    )
    hits = db.search_modules("NullReference", project="Acme", user=admin)
    assert any(h.id == mod.id for h in hits)


def test_module_project_isolation(db: Database):
    admin = _admin(db)
    a = db.save_module("Acme", "a-mod", "A", "ui", "python", user=admin)
    db.save_module("Other", "b-mod", "B", "ui", "python", user=admin)
    db.save_module_file(a.id, "a.py", "code", "print('acme-only')", user=admin)
    hits = db.search_modules("acme-only", project="Acme", user=admin)
    assert all(h.project == "Acme" for h in hits)
    assert db.search_modules("acme-only", project="Other", user=admin) == []


def test_module_forbidden_for_unassigned_user(db: Database):
    user, _token = db.create_user("dev1", projects=[])
    with pytest.raises(ForbiddenError):
        db.save_module(
            "Acme", "x", "X", "other", "other", user=user
        )


def test_cannot_delete_project_with_modules(db: Database):
    admin = _admin(db)
    db.save_module("Acme", "keep", "Keep", "other", "other", user=admin)
    proj = db.get_project_by_name("Acme")
    assert proj is not None
    with pytest.raises(ValueError, match="modules"):
        db.delete_project(proj.id)


def test_project_rename_updates_modules(db: Database):
    admin = _admin(db)
    mod = db.save_module("Acme", "rename-me", "R", "other", "other", user=admin)
    proj = db.get_project_by_name("Acme")
    assert proj is not None
    db.update_project(proj.id, new_name="Acme2")
    refreshed = db.get_module(mod.id)
    assert refreshed is not None
    assert refreshed.project == "Acme2"


def test_delete_module(db: Database):
    admin = _admin(db)
    mod = db.save_module("Acme", "gone", "Gone", "other", "other", user=admin)
    db.save_module_file(mod.id, "a.py", "code", "print(1)", user=admin)
    assert db.delete_module(mod.id, user=admin) is True
    assert db.get_module(mod.id) is None
    assert db.list_module_files(mod.id) == []


def test_duplicate_slug_rejected(db: Database):
    admin = _admin(db)
    db.save_module("Acme", "dup", "One", "other", "other", user=admin)
    with pytest.raises(ValueError, match="already exists"):
        db.save_module("Acme", "dup", "Two", "other", "other", user=admin)
