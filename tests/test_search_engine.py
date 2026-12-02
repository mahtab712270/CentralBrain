"""Search Engine RAG + Q&A log persistence tests."""

from __future__ import annotations

import pytest
from central_brain.search_engine.pipeline import run_search_engine
from central_brain.search_engine.schema import ensure_schema, reset_schema_flag
from central_brain.search_engine.store import list_logs
from central_brain.server import create_app
from starlette.testclient import TestClient


@pytest.fixture()
def client(db):
    with TestClient(create_app(db=db)) as ac:
        yield ac


def test_search_engine_logs_without_llm(db, admin_token, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)

    db.save(
        project="SEProj",
        category="database",
        content="The project uses PostgreSQL 16 and pgvector for embeddings.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    mod = db.save_module(
        "SEProj",
        "auth-pack",
        "Auth Pack",
        "auth",
        "python",
        description="Reusable JWT auth feature pack.",
        incorporate_notes="Copy auth/ into the app and wire middleware.",
        user=admin,
    )
    db.save_module_file(
        mod.id,
        "auth/jwt.py",
        "code",
        "def issue_token(user_id: int) -> str:\n    return 'token'\n",
        user=admin,
    )

    out = run_search_engine(
        db=db,
        user=admin,
        project="SEProj",
        question="What database does the project use?",
        source="api",
    )
    assert out["stop_reason"] in ("complete", "no_evidence")
    assert out.get("related_memories") or out.get("related_modules")
    assert out.get("log_id") is not None

    logs = list_logs(db, user=admin, project="SEProj", limit=10)
    assert len(logs) >= 1
    assert logs[0]["question"] == "What database does the project use?"
    assert logs[0]["source"] == "api"
    assert logs[0]["id"] == out["log_id"]


def test_search_engine_citation_filtering(db, admin_token, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)

    mem = db.save(
        project="SECite",
        category="architecture",
        content="API layer uses Starlette and FastMCP.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    mod = db.save_module(
        "SECite",
        "ui-kit",
        "UI Kit",
        "ui",
        "python",
        description="Bootstrap admin UI kit.",
        user=admin,
    )
    db.save_module_file(mod.id, "templates/base.html", "ui", "<html></html>", user=admin)

    def fake_retrieve_modules(db_, query, *, project, user, limit=5):
        from central_brain.search_engine.context import module_to_context_dict

        m = db_.get_module(mod.id)
        files = db_.list_module_files(mod.id)
        return [module_to_context_dict(m, files)]

    def fake_llm(**kwargs):
        return {
            "answer": "Starlette + FastMCP; reuse UI Kit.",
            "supporting_memory_ids": [mem.id, 99999],
            "supporting_module_ids": [mod.id, 88888],
            "confidence": 0.9,
            "grounded": True,
            "unsupported_claims": [],
            "llm": True,
        }

    monkeypatch.setattr(
        "central_brain.search_engine.pipeline._retrieve_modules",
        fake_retrieve_modules,
    )
    monkeypatch.setattr(
        "central_brain.search_engine.pipeline._call_search_engine_llm",
        fake_llm,
    )

    out = run_search_engine(
        db=db,
        user=admin,
        project="SECite",
        question="What stack and UI pack should I use?",
        source="mcp",
    )
    assert out["grounded"] is True
    support_mem = {m["id"] for m in out["supporting_memories"]}
    support_mod = {m["id"] for m in out["supporting_modules"]}
    assert support_mem == {mem.id}
    assert support_mod == {mod.id}
    assert 99999 not in support_mem
    assert 88888 not in support_mod
    assert out["log_id"] is not None

    logs = list_logs(db, user=admin, project="SECite", limit=5)
    assert logs[0]["supporting_memory_ids"] == [mem.id]
    assert logs[0]["supporting_module_ids"] == [mod.id]
    assert logs[0]["source"] == "mcp"


def test_search_engine_no_evidence(db, admin_token, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)

    out = run_search_engine(
        db=db,
        user=admin,
        project="SEEmpty",
        question="What is the discount rule?",
        source="ui",
    )
    assert out["stop_reason"] == "no_evidence"
    assert out["grounded"] is False
    assert out["log_id"] is not None
    logs = list_logs(db, user=admin, project="SEEmpty", limit=5)
    assert logs[0]["stop_reason"] == "no_evidence"


def test_search_engine_ajax_api(client, admin_token, db, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)
    mem = db.save(
        project="SEAjax",
        category="database",
        content="Uses PostgreSQL for durable storage.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    headers = {"Authorization": f"Bearer {admin_token}"}
    page = client.get("/search-engine", headers=headers)
    assert page.status_code == 200
    assert 'id="se-form"' in page.text
    assert 'id="seMemoryModal"' in page.text
    assert 'id="se-flow"' in page.text
    assert 'id="se-brain"' in page.text
    assert "/api/search-engine" in page.text
    assert "/api/search-engine/stream" in page.text
    assert "/api/search-engine/brain" in page.text
    assert 'id="seModuleModal"' in page.text
    assert "consumeSse" in page.text
    assert 'target="_blank"' in page.text
    assert "linkBlank" in page.text
    assert "updateVisuals" in page.text
    assert "HRISFA" not in page.text
    assert "data-se-example" in page.text
    assert "Ask about architecture, decisions, conventions, or reusable modules" in page.text

    resp = client.post(
        "/api/search-engine",
        headers=headers,
        json={
            "project": "SEAjax",
            "question": "What database is used?",
            "source": "ui",
            "include_history": True,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "answer" in data
    assert data.get("log_id") is not None
    assert "timing" in (data.get("metadata") or {})
    assert "history" in data
    assert isinstance(data["history"], list)
    assert len(data["history"]) >= 1

    hist = client.get(
        "/api/search-engine/history",
        headers=headers,
        params={"project": "SEAjax"},
    )
    assert hist.status_code == 200
    assert len(hist.json()["logs"]) >= 1

    detail = client.get(f"/api/search-engine/memory/{mem.id}", headers=headers)
    assert detail.status_code == 200
    payload = detail.json()["memory"]
    assert payload["id"] == mem.id
    assert "PostgreSQL" in payload["content"]

    mod = db.save_module(
        "SEAjax",
        "ajax-pack",
        "Ajax Pack",
        "other",
        "python",
        description="Pack for ajax tests.",
        user=admin,
    )
    db.save_module_file(
        mod.id, "src/main.py", "code", "print('hello')\n", user=admin
    )
    mod_detail = client.get(f"/api/search-engine/module/{mod.id}", headers=headers)
    assert mod_detail.status_code == 200
    mod_payload = mod_detail.json()["module"]
    assert mod_payload["id"] == mod.id
    assert any(f.get("path") == "src/main.py" for f in mod_payload.get("files") or [])

    from central_brain.search_engine.store import record_log

    hydrated_id = record_log(
        db,
        request_id="test-hydrate",
        project="SEAjax",
        question="What database is used?",
        answer="PostgreSQL is used for durable storage.",
        grounded=True,
        confidence=0.9,
        stop_reason="complete",
        supporting_memory_ids=[mem.id],
        supporting_module_ids=[],
        user_id=admin.id,
        source="ui",
    )
    assert hydrated_id is not None
    loaded = client.get(f"/api/search-engine/logs/{hydrated_id}", headers=headers)
    assert loaded.status_code == 200
    body = loaded.json()
    assert body["log_id"] == hydrated_id
    assert body["answer"].startswith("PostgreSQL")
    assert body["supporting_memory_ids"] == [mem.id]
    assert len(body["supporting_memories"]) == 1
    assert body["supporting_memories"][0]["id"] == mem.id
    assert body["metadata"]["from_log"] is True

    missing = client.get("/api/search-engine/logs/99999999", headers=headers)
    assert missing.status_code == 404


def test_search_engine_brain_api(client, admin_token, db):
    admin = db.get_user_by_token(admin_token)
    a = db.save(
        project="SEBrain",
        category="architecture",
        content="Search Engine uses Starlette routes under central_brain/search_engine.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    b = db.save(
        project="SEBrain",
        category="architecture",
        content="Brain expands one hop via memory_links for cited memories.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )
    link = db.create_memory_link(
        from_memory_id=a.id,
        to_memory_id=b.id,
        relationship="supports",
        confidence=0.9,
        source="developer_confirmed",
        user=admin,
    )
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = client.get(
        "/api/search-engine/brain",
        headers=headers,
        params={"project": "SEBrain", "ids": str(a.id), "expand": 1},
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["project"] == "SEBrain"
    node_ids = {n["id"] for n in payload["nodes"]}
    assert a.id in node_ids
    assert b.id in node_ids
    assert any(n["id"] == a.id and n["seed"] for n in payload["nodes"])
    assert any(n["id"] == b.id and not n["seed"] for n in payload["nodes"])
    assert any(
        e["id"] == link.id and e["from"] == a.id and e["to"] == b.id
        for e in payload["edges"]
    )
    assert payload["metadata"]["node_count"] == 2
    assert payload["metadata"]["edge_count"] == 1

    bad = client.get(
        "/api/search-engine/brain",
        headers=headers,
        params={"ids": str(a.id)},
    )
    assert bad.status_code == 400


def test_rank_module_files_prefers_query_match():
    from central_brain.search_engine.context import (
        FILE_PREVIEW_CHARS,
        pack_module_section,
        rank_module_files,
    )

    files = [
        {"id": 1, "path": "zzz/readme.md", "kind": "doc", "content": "overview"},
        {"id": 2, "path": "auth/jwt.py", "kind": "code", "content": "def issue_token(): pass"},
        {"id": 3, "path": "aaa/util.py", "kind": "code", "content": "helpers"},
    ]
    ranked = rank_module_files("jwt auth token", files)
    assert ranked[0]["path"] == "auth/jwt.py"

    packed = pack_module_section(
        [
            {
                "id": 9,
                "slug": "auth",
                "title": "Auth",
                "category": "auth",
                "stack": "python",
                "description": "Auth pack",
                "incorporate_notes": "wire middleware",
                "files": files
                + [
                    {
                        "id": 4,
                        "path": "extra/deep.py",
                        "kind": "code",
                        "content": "x" * 5000,
                    }
                ],
            }
        ],
        query="jwt",
        char_budget=3000,
    )
    assert "auth/jwt.py" in packed
    assert len(packed) <= 3000 + 50  # header overhead slack
    # Preview length respects FILE_PREVIEW_CHARS when budget allows
    assert FILE_PREVIEW_CHARS >= 2500


def test_search_engine_dual_analyst_merge(db, admin_token, monkeypatch):
    monkeypatch.setenv("MEMORY_LLM_API_KEY", "test-key")
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)
    mem = db.save(
        project="SEDual",
        category="architecture",
        content="Acme uses Postgres.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    mod = db.save_module(
        "SEDual",
        "db-pack",
        "DB Pack",
        "database",
        "python",
        description="DB helpers",
        user=admin,
    )
    db.save_module_file(mod.id, "db/conn.py", "code", "ENGINE = 'postgres'\n", user=admin)

    def fake_retrieve_modules(db_, query, *, project, user, limit=5):
        from central_brain.search_engine.context import module_to_context_dict

        m = db_.get_module(mod.id)
        files = db_.list_module_files(mod.id)
        return [module_to_context_dict(m, files, query=query)]

    def fake_mem(**kwargs):
        return {
            "notes": "Postgres is the database.",
            "supporting_memory_ids": [mem.id],
            "confidence": 0.9,
            "llm": True,
        }

    def fake_mod(**kwargs):
        return {
            "notes": "DB Pack has path=db/conn.py",
            "supporting_module_ids": [mod.id],
            "key_paths": ["path=db/conn.py"],
            "confidence": 0.85,
            "llm": True,
        }

    def fake_synth(**kwargs):
        ma = kwargs.get("memory_analyst") or {}
        mo = kwargs.get("module_analyst") or {}
        assert "Postgres" in (ma.get("notes") or "")
        assert "db/conn.py" in (mo.get("notes") or "")
        return {
            "answer": "Uses Postgres via DB Pack.",
            "supporting_memory_ids": [mem.id],
            "supporting_module_ids": [mod.id],
            "confidence": 0.92,
            "grounded": True,
            "unsupported_claims": [],
            "llm": True,
        }

    monkeypatch.setattr(
        "central_brain.search_engine.pipeline._retrieve_modules",
        fake_retrieve_modules,
    )
    monkeypatch.setattr(
        "central_brain.search_engine.pipeline._call_memory_analyst",
        fake_mem,
    )
    monkeypatch.setattr(
        "central_brain.search_engine.pipeline._call_module_analyst",
        fake_mod,
    )
    monkeypatch.setattr(
        "central_brain.search_engine.pipeline._call_search_engine_llm",
        fake_synth,
    )

    out = run_search_engine(
        db=db,
        user=admin,
        project="SEDual",
        question="What database and pack?",
        source="api",
    )
    assert out["grounded"] is True
    assert out["metadata"]["dual_analyst"] is True
    timing = out["metadata"]["timing"]
    assert "retrieve_ms" in timing
    assert "analyst_mem_ms" in timing
    assert "analyst_mod_ms" in timing
    assert "synth_ms" in timing
    assert "total_ms" in timing
    support_mod = out["supporting_modules"][0]
    assert support_mod["id"] == mod.id
    assert any(f.get("path") == "db/conn.py" for f in support_mod.get("files") or [])


def test_search_engine_stream_sse(client, admin_token, db, monkeypatch):
    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)
    db.save(
        project="SEStream",
        category="database",
        content="Uses PostgreSQL 16.",
        importance=5,
        source="developer_confirmed",
        user=admin,
    )
    headers = {"Authorization": f"Bearer {admin_token}"}
    with client.stream(
        "POST",
        "/api/search-engine/stream",
        headers=headers,
        json={
            "project": "SEStream",
            "question": "What database is used?",
            "source": "ui",
            "include_history": False,
        },
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in (resp.headers.get("content-type") or "")
        body = b"".join(resp.iter_bytes()).decode("utf-8")
    assert "event: stage" in body
    assert "event: done" in body
    assert "PostgreSQL" in body or "answer" in body


def test_search_engine_module_detail_acl(client, admin_token, db):
    admin = db.get_user_by_token(admin_token)
    mod = db.save_module(
        "SEAcl",
        "secret-pack",
        "Secret Pack",
        "other",
        "python",
        description="Private",
        user=admin,
    )
    db.save_module_file(mod.id, "a.py", "code", "x=1\n", user=admin)
    headers_admin = {"Authorization": f"Bearer {admin_token}"}
    ok = client.get(f"/api/search-engine/module/{mod.id}", headers=headers_admin)
    assert ok.status_code == 200

    _user, token = db.create_user("seacluser", role="user", projects=[])
    headers_user = {"Authorization": f"Bearer {token}"}
    denied = client.get(f"/api/search-engine/module/{mod.id}", headers=headers_user)
    assert denied.status_code in (403, 404)


def test_search_engine_requires_user(db, admin_token, monkeypatch):
    """Pipeline / store / brain must fail closed when user is missing."""
    from central_brain.models import ForbiddenError
    from central_brain.search_engine.brain import build_result_brain
    from central_brain.search_engine.store import get_log, hydrate_log_result, list_logs

    monkeypatch.delenv("MEMORY_LLM_API_KEY", raising=False)
    admin = db.get_user_by_token(admin_token)
    reset_schema_flag()
    ensure_schema(db)
    db.save(
        project="SEAuth",
        category="architecture",
        content="Auth Z requires a user on every Search Engine call.",
        importance=4,
        source="developer_confirmed",
        user=admin,
    )

    out = run_search_engine(
        db=db,
        user=None,
        project="SEAuth",
        question="What about auth?",
        source="api",
    )
    assert out["stop_reason"] == "forbidden"

    with pytest.raises(ForbiddenError):
        list_logs(db, user=None, project="SEAuth", limit=5)

    logged = run_search_engine(
        db=db,
        user=admin,
        project="SEAuth",
        question="What about auth?",
        source="api",
    )
    assert logged.get("log_id") is not None
    with pytest.raises(ForbiddenError):
        get_log(db, int(logged["log_id"]), user=None)
    with pytest.raises(ForbiddenError):
        hydrate_log_result(db, {"id": logged["log_id"], "project": "SEAuth"}, user=None)
    with pytest.raises(ForbiddenError):
        build_result_brain(db, user=None, project="SEAuth", seed_ids=[])


def test_search_engine_mermaid_xss_hardening():
    """Flowchart renderer must not inject Q/A via innerHTML; use strict Mermaid."""
    from pathlib import Path

    html = (
        Path(__file__).resolve().parents[1]
        / "central_brain"
        / "search_engine"
        / "templates"
        / "search_engine.html"
    ).read_text(encoding="utf-8")
    assert 'securityLevel: "strict"' in html
    assert "pre.textContent = def" in html
    assert "return esc(" in html
    assert 'flowEl.innerHTML = \'<pre class="mermaid"' not in html
    assert "/static/js/vendor/mermaid.min.js" in html
    assert "/static/js/vendor/vis-network.min.js" in html
    vendor = (
        Path(__file__).resolve().parents[1]
        / "central_brain"
        / "web"
        / "static"
        / "js"
        / "vendor"
    )
    assert (vendor / "mermaid.min.js").is_file()
    assert (vendor / "vis-network.min.js").is_file()


def test_module_html_download_octet_stream(client, admin_token, db):
    admin = db.get_user_by_token(admin_token)
    mod = db.save_module(
        "SEHtml",
        "html-pack",
        "HTML Pack",
        "other",
        "python",
        description="Has HTML",
        user=admin,
    )
    mf = db.save_module_file(
        mod.id,
        "ui/widget.html",
        "ui",
        "<script>alert(1)</script>\n",
        user=admin,
    )
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = client.get(f"/modules/{mod.id}/files/{mf.id}/download", headers=headers)
    assert resp.status_code == 200
    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    assert ctype == "application/octet-stream"
    assert "attachment" in (resp.headers.get("content-disposition") or "").lower()
