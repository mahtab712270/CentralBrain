"""Tests for project_memory_stats extensions and project_memory_graph."""

from __future__ import annotations

import pytest
from central_brain.models import ForbiddenError


@pytest.fixture()
def admin(db, admin_token):
    return db.get_user_by_token(admin_token)


def test_project_memory_stats_breakdowns(db, admin):
    project = "VizStats"
    db.save(
        project=project,
        category="architecture",
        content="Uses PostgreSQL only for persistence.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    db.save(
        project=project,
        category="convention",
        content="UI project fields use a select dropdown.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    stats = db.project_memory_stats(project, user=admin)
    assert stats["project"] == project
    assert stats["active_memories"] >= 2
    assert "architecture" in stats["by_category"]
    assert "convention" in stats["by_category"]
    assert stats["by_importance"]["5"] >= 1
    assert stats["by_importance"]["4"] >= 1
    assert isinstance(stats["by_embedding_status"], dict)
    assert "relationships" in stats
    assert "total_relationships" in stats


def test_project_memory_graph_nodes_and_edges(db, admin):
    project = "VizGraph"
    a = db.save(
        project=project,
        category="architecture",
        content="Hybrid search merges FTS and pgvector.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project=project,
        category="decision",
        content="Default embedding model is bge-small-en-v1.5.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    link = db.create_memory_link(
        from_memory_id=a.id,
        to_memory_id=b.id,
        relationship="supports",
        confidence=0.85,
        source="developer_confirmed",
        user=admin,
    )
    graph = db.project_memory_graph(project, user=admin, limit_nodes=50)
    assert graph["project"] == project
    ids = {n["id"] for n in graph["nodes"]}
    assert a.id in ids and b.id in ids
    assert all("label" in n and "category" in n for n in graph["nodes"])
    edge_ids = {e["id"] for e in graph["edges"]}
    assert link.id in edge_ids
    edge = next(e for e in graph["edges"] if e["id"] == link.id)
    assert edge["from"] == a.id and edge["to"] == b.id
    assert edge["relationship"] == "supports"
    assert graph["metadata"]["truncated"] is False
    assert graph["metadata"]["node_count"] >= 2


def test_project_memory_graph_forbidden(db, admin):
    project = "VizForbidden"
    db.save(
        project=project,
        category="workflow",
        content="Start sessions with memory_context.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    _u, token = db.create_user("vizuser", role="user")
    other = db.get_user_by_token(token)
    with pytest.raises(ForbiddenError):
        db.project_memory_graph(project, user=other)
