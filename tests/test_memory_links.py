"""Phase 5 memory_links tests."""

from __future__ import annotations

import pytest
from central_brain.models import ForbiddenError, ValidationError


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def _pair(db, admin, project="P5Links"):
    a = db.save(
        project=project,
        category="database",
        content="Project uses PostgreSQL 16.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project=project,
        category="database",
        content="Project-scoped memory queries enforce ACL.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    return a, b


def test_create_list_delete_link(db, admin):
    a, b = _pair(db, admin)
    link = db.create_memory_link(
        from_memory_id=a.id,
        to_memory_id=b.id,
        relationship="supports",
        confidence=0.9,
        source="developer_confirmed",
        user=admin,
    )
    assert link.relationship == "supports"
    listed = db.list_memory_links(memory_id=a.id, user=admin)
    assert any(item.id == link.id for item in listed)
    found = db.find_related_memories(a.id, user=admin)
    assert any(m.id == b.id for m, _ in found)
    db.delete_memory_link(link.id, user=admin)
    assert db.list_memory_links(memory_id=a.id, user=admin) == []


def test_invalid_type_rejected(db, admin):
    a, b = _pair(db, admin)
    with pytest.raises(ValidationError):
        db.create_memory_link(
            from_memory_id=a.id,
            to_memory_id=b.id,
            relationship="friends_with",
            user=admin,
        )


def test_self_link_rejected(db, admin):
    a, _b = _pair(db, admin)
    with pytest.raises(ValidationError):
        db.create_memory_link(
            from_memory_id=a.id,
            to_memory_id=a.id,
            relationship="related_to",
            user=admin,
        )


def test_cross_project_rejected(db, admin):
    a = db.save(
        project="P5A",
        category="database",
        content="A uses PostgreSQL.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project="P5B",
        category="database",
        content="B uses PostgreSQL.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    with pytest.raises(ValidationError):
        db.create_memory_link(
            from_memory_id=a.id,
            to_memory_id=b.id,
            relationship="related_to",
            user=admin,
        )


def test_duplicate_rejected(db, admin):
    a, b = _pair(db, admin)
    db.create_memory_link(
        from_memory_id=a.id,
        to_memory_id=b.id,
        relationship="depends_on",
        confidence=0.8,
        user=admin,
    )
    with pytest.raises(ValidationError):
        db.create_memory_link(
            from_memory_id=a.id,
            to_memory_id=b.id,
            relationship="depends_on",
            confidence=0.9,
            user=admin,
        )


def test_high_impact_needs_confidence(db, admin):
    a, b = _pair(db, admin)
    with pytest.raises(ValidationError):
        db.create_memory_link(
            from_memory_id=a.id,
            to_memory_id=b.id,
            relationship="contradicts",
            confidence=0.4,
            user=admin,
        )


def test_acl_on_links(db, admin):
    a, b = _pair(db, admin, project="SecretProj")
    _u, token = db.create_user("p5linkuser", role="user")
    user = db.get_user_by_token(token)
    with pytest.raises(ForbiddenError):
        db.create_memory_link(
            from_memory_id=a.id,
            to_memory_id=b.id,
            relationship="supports",
            user=user,
        )
