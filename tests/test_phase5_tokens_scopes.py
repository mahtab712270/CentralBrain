"""Token lifecycle and per-project scopes. Existing tokens stay valid (no expiry)."""

from __future__ import annotations

import pytest
from central_brain.models import ForbiddenError


def test_new_and_existing_tokens_have_no_expiry(db, admin_token):
    admin = db.get_user_by_token(admin_token)
    assert admin is not None
    with db.connect() as conn:
        row = conn.execute("SELECT token_expires_at, token_revoked_at FROM users WHERE id = %s", (admin.id,)).fetchone()
    assert row["token_expires_at"] is None
    assert row["token_revoked_at"] is None


def test_revoke_takes_effect_on_next_lookup(db):
    user, token = db.create_user("phase5-revoke", projects=["Acme"])
    assert db.get_user_by_token(token) is not None
    db.revoke_token(user.id)
    assert db.get_user_by_token(token) is None
    # Rotation issues a new token; the revoked hash stays unusable.
    new_token = db.regenerate_token(user.id)
    assert new_token != token
    assert db.get_user_by_token(token) is None
    assert db.get_user_by_token(new_token) is not None


def test_expired_token_is_rejected(db):
    user, token = db.create_user("phase5-expire", projects=["Acme"])
    with db.connect() as conn:
        conn.execute("UPDATE users SET token_expires_at = NOW() - INTERVAL '1 hour' WHERE id = %s", (user.id,))
        conn.commit()
    assert db.get_user_by_token(token) is None


def test_existing_membership_is_admin_scope(db, admin_token):
    user, token = db.create_user("phase5-scope-user", projects=["Acme"])
    assert db.project_scope(user, "Acme") == "admin"
    assert db.can_access_project(user, "Acme", "admin")
    db.require_project_write(user, "Acme")


def test_read_scope_cannot_claim_write(db, admin_token):
    user, token = db.create_user("phase5-reader")
    db.assign_project(user.id, "Acme", scope="read")
    assert db.can_access_project(user, "Acme", "read")
    assert db.can_access_project(user, "Acme", "write") is False
    with pytest.raises(ForbiddenError):
        db.require_project_write(user, "Acme")


def test_audit_log_records_admin_actions(db, admin_token):
    user, token = db.create_user("phase5-audit", projects=["Acme"])
    with db.connect() as conn:
        row = conn.execute(
            "SELECT action, username FROM audit_log WHERE action = 'user.create' AND target_id = %s",
            (str(user.id),),
        ).fetchone()
    assert row is not None
    assert row["action"] == "user.create"
