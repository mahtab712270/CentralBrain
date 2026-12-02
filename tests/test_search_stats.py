"""Tests for memory search access logs, LLM usage, and admin search-stats dashboard."""

from __future__ import annotations

import pytest
from central_brain.db.database import Database
from central_brain.intelligence.llm_usage import (
    estimate_tokens_from_text,
    parse_openai_usage,
    record_llm_usage_fail_open,
)
from central_brain.search_log import search_and_log
from central_brain.server import create_app
from starlette.testclient import TestClient


@pytest.fixture()
def client(db: Database):
    app = create_app(db=db)
    with TestClient(app) as ac:
        yield ac


def test_record_search_log_and_stats(db: Database, admin_user):
    mid = db.save(
        project="Acme",
        category="decision",
        content="Use hybrid search by default for memory_search",
        importance=4,
        source="developer_confirmed",
        user=admin_user,
    ).id
    lid = db.record_search_log(
        query="hybrid search",
        mode="hybrid",
        project="Acme",
        hit_count=1,
        result_ids=[mid],
        latency_ms=12,
        user_id=admin_user.id,
        source="api",
    )
    assert lid > 0

    db.record_search_log(
        query="missing thing",
        mode="keyword",
        project="Acme",
        hit_count=0,
        result_ids=[],
        latency_ms=5,
        user_id=admin_user.id,
        source="mcp",
    )

    stats = db.search_stats(days=7, project="Acme")
    assert stats["total_searches"] == 2
    assert stats["zero_hit_count"] == 1
    assert stats["zero_hit_rate"] == 0.5
    assert stats["unique_users"] == 1
    assert stats["by_mode"].get("hybrid") == 1
    assert stats["by_mode"].get("keyword") == 1
    assert stats["by_source"].get("api") == 1
    assert stats["by_source"].get("mcp") == 1

    top = db.list_top_queries(days=7, project="Acme")
    assert any(t["query"] == "hybrid search" for t in top)
    assert db.count_top_queries(days=7, project="Acme") >= 2

    logs = db.list_search_logs(days=7, project="Acme")
    assert len(logs) == 2
    assert logs[0]["username"]  # joined from users
    assert db.count_search_logs(days=7, project="Acme") == 2


def test_secret_query_redacted(db: Database, admin_user):
    db.record_search_log(
        query="api_key=sk-secret-value-here",
        mode="hybrid",
        project="Acme",
        hit_count=0,
        user_id=admin_user.id,
        source="ui",
    )
    logs = db.list_search_logs(days=7, project="Acme")
    assert logs[0]["query"] == "[redacted]"


def test_search_and_log_fail_open(db: Database, admin_user, monkeypatch):
    db.save(
        project="Acme",
        category="convention",
        content="Postgres is the only datastore",
        importance=3,
        source="developer_confirmed",
        user=admin_user,
    )

    def boom(**_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "record_search_log", boom)
    results = search_and_log(
        db,
        query="Postgres",
        project="Acme",
        user=admin_user,
        mode="keyword",
        source="api",
    )
    assert len(results) >= 1


def test_api_search_writes_log(client: TestClient, admin_token: str, db: Database):
    headers = {"Authorization": f"Bearer {admin_token}"}
    client.post(
        "/api/save",
        headers=headers,
        json={
            "project": "Acme",
            "category": "decision",
            "content": "Search logging covers api source",
            "importance": 3,
            "source": "developer_confirmed",
        },
    )
    resp = client.get(
        "/api/search",
        headers=headers,
        params={"q": "Search logging", "project": "Acme", "mode": "keyword"},
    )
    assert resp.status_code == 200
    logs = db.list_search_logs(days=7, project="Acme")
    assert any(r["source"] == "api" and "Search logging" in r["query"] for r in logs)


def test_parse_openai_usage_and_estimate():
    parsed = parse_openai_usage(
        {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
    )
    assert parsed["prompt_tokens"] == 10
    assert parsed["completion_tokens"] == 5
    assert parsed["total_tokens"] == 15
    assert parsed["estimated"] is False

    missing = parse_openai_usage({})
    assert missing["estimated"] is True
    assert missing["total_tokens"] == 0

    assert estimate_tokens_from_text("abcd", "efgh") == 2


def test_record_llm_usage_and_stats(db: Database, admin_user):
    lid = db.record_llm_usage(
        purpose="judge",
        model="qwen3:8b",
        project="Acme",
        user_id=admin_user.id,
        prompt_tokens=100,
        completion_tokens=20,
        total_tokens=120,
        estimated=False,
        latency_ms=40,
        ok=True,
    )
    assert lid > 0
    db.record_llm_usage(
        purpose="reason",
        model="qwen3:30b",
        project="Acme",
        prompt_tokens=200,
        completion_tokens=50,
        total_tokens=250,
        estimated=True,
        latency_ms=100,
        ok=True,
    )
    stats = db.llm_usage_stats(days=7, project="Acme")
    assert stats["total_calls"] == 2
    assert stats["total_tokens"] == 370
    assert stats["by_purpose"]["judge"]["tokens"] == 120
    assert db.count_llm_usage_logs(days=7, project="Acme") == 2
    rows = db.list_llm_usage_logs(days=7, project="Acme", limit=10)
    assert len(rows) == 2
    assert any(r["purpose"] == "judge" for r in rows)


def test_record_llm_usage_fail_open(db: Database, monkeypatch):
    def boom(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "record_llm_usage", boom)
    # Must not raise
    record_llm_usage_fail_open(
        purpose="extract",
        model="x",
        project="Acme",
        total_tokens=1,
        db=db,
    )


def test_search_stats_admin_only(
    client: TestClient, admin_token: str, db: Database
):
    headers = {"Authorization": f"Bearer {admin_token}"}
    page = client.get("/admin/search-stats", headers=headers)
    assert page.status_code == 200
    assert "Search stats" in page.text
    assert 'href="/admin/search-stats"' in page.text
    assert "top-queries-table" in page.text
    assert "recent-searches-table" in page.text
    assert "llm-usage-table" in page.text
    assert "AI calls" in page.text

    api = client.get("/api/admin/search-stats", headers=headers)
    assert api.status_code == 200
    body = api.json()
    assert "stats" in body
    assert "llm_usage" in body

    _user, token = db.create_user("searchstatsuser", role="user", projects=["Acme"])
    uh = {"Authorization": f"Bearer {token}"}
    forbidden = client.get("/admin/search-stats", headers=uh)
    assert forbidden.status_code == 403
    forbidden_api = client.get("/api/admin/search-stats", headers=uh)
    assert forbidden_api.status_code == 403


def test_admin_datatables_ssp_and_acl(
    client: TestClient, admin_token: str, db: Database, admin_user
):
    headers = {"Authorization": f"Bearer {admin_token}"}
    db.record_search_log(
        query="datatable query one",
        mode="hybrid",
        project="Acme",
        hit_count=1,
        user_id=admin_user.id,
        source="api",
    )
    db.record_search_log(
        query="datatable query two",
        mode="keyword",
        project="Acme",
        hit_count=0,
        user_id=admin_user.id,
        source="ui",
    )
    db.record_llm_usage(
        purpose="judge",
        model="test-model",
        project="Acme",
        user_id=admin_user.id,
        prompt_tokens=11,
        completion_tokens=2,
        total_tokens=13,
        latency_ms=9,
        ok=True,
    )

    params = {
        "draw": 1,
        "start": 0,
        "length": 25,
        "days": 7,
        "project": "Acme",
        "search[value]": "",
        "order[0][column]": 0,
        "order[0][dir]": "desc",
    }

    top = client.get("/api/admin/top-queries/datatable", headers=headers, params=params)
    assert top.status_code == 200
    tj = top.json()
    assert tj["recordsTotal"] >= 2
    assert tj["recordsFiltered"] >= 2
    assert any("datatable query" in (r.get("query") or "") for r in tj["data"])

    logs = client.get(
        "/api/admin/search-logs/datatable", headers=headers, params=params
    )
    assert logs.status_code == 200
    lj = logs.json()
    assert lj["recordsTotal"] >= 2
    assert len(lj["data"]) >= 1

    llm = client.get(
        "/api/admin/llm-usage/datatable", headers=headers, params=params
    )
    assert llm.status_code == 200
    uj = llm.json()
    assert uj["recordsTotal"] >= 1
    assert any(r.get("purpose") == "judge" for r in uj["data"])

    # Phase 8 (D5): a project admin may read stats for their own project only;
    # an Editor may not.
    _admin_user, admin_token = db.create_user(
        "dtaclpadmin", role="user", projects=["Acme"], project_scope="admin"
    )
    ah = {"Authorization": f"Bearer {admin_token}"}
    assert (
        client.get("/api/admin/search-logs/datatable", headers=ah, params=params).status_code
        == 200
    )
    no_project = {k: v for k, v in params.items() if k != "project"}
    assert (
        client.get("/api/admin/search-logs/datatable", headers=ah, params=no_project).status_code
        == 403
    )

    _user, token = db.create_user(
        "dtacluser", role="user", projects=["Acme"], project_scope="write"
    )
    uh = {"Authorization": f"Bearer {token}"}
    assert (
        client.get(
            "/api/admin/search-logs/datatable", headers=uh, params=params
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/admin/top-queries/datatable", headers=uh, params=params
        ).status_code
        == 403
    )
    assert (
        client.get(
            "/api/admin/llm-usage/datatable", headers=uh, params=params
        ).status_code
        == 403
    )
