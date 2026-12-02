"""User and project-assignment unit tests."""

from __future__ import annotations

import pytest
from central_brain.db.database import Database
from central_brain.models import ForbiddenError, ValidationError


@pytest.fixture()
def admin_token() -> str:
    return "bootstrap-admin-token"


def test_bootstrap_creates_super_admin(db: Database):
    assert db.bootstrap_info is not None
    admin = db.get_user_by_token("bootstrap-admin-token")
    assert admin is not None
    assert admin.is_super_admin
    # Second init does not re-bootstrap
    db2 = Database(db.path, bootstrap=True, admin_token_path=db.admin_token_path)
    assert db2.bootstrap_info is None


def test_project_isolation_and_sharing(db: Database):
    alice, _ = db.create_user("alice", projects=["Acme"])
    bob, _ = db.create_user("bob", projects=["Other"])
    db.assign_project(bob.id, "Acme")

    db.save(
        "Acme",
        "architecture",
        "Acme layered services",
        5,
        "developer_confirmed",
        user=alice,
    )
    with pytest.raises(ForbiddenError):
        db.context("Other", user=alice)

    # Bob can see shared Acme
    ctx = db.context("Acme", user=bob)
    assert len(ctx) == 1

    with pytest.raises(ForbiddenError):
        db.save("Secret", "api", "Nope", user=bob)


def test_user_profile_fields(db: Database):
    user, _ = db.create_user(
        "profiled",
        projects=["Acme"],
        display_name="Pat Example",
        email="pat@example.com",
        notes="Works on Acme",
    )
    assert user.display_name == "Pat Example"
    assert user.email == "pat@example.com"
    updated = db.update_user_profile(
        user.id, display_name="Pat Two", email="pat2@example.com", notes=""
    )
    assert updated.display_name == "Pat Two"
    assert updated.email == "pat2@example.com"
    with pytest.raises(ValidationError):
        db.update_user_profile(user.id, email="not-an-email")


def test_user_cannot_save_without_assignment(db: Database):
    user, _ = db.create_user("solo")
    with pytest.raises(ForbiddenError):
        db.save("Acme", "bug", "fix me", user=user)
