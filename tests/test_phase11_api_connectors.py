"""Phase 11.4: GitHub and Google Drive API connectors with mocked HTTP (no real credentials)."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from central_brain.capabilities.connectors import http_api, pipeline
from central_brain.capabilities.connectors.gdrive import EXPORTS, DriveAdapter
from central_brain.capabilities.connectors.github import GitHubAdapter
from central_brain.models import ValidationError

FAKE_PAT = "test-pat-not-real"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    monkeypatch.setenv("CENTRALBRAIN_SECRETS_DIR", str(tmp_path / "secrets"))
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "github-pat").write_text(FAKE_PAT, encoding="utf-8")
    (tmp_path / "secrets" / "google-drive.json").write_text(
        json.dumps({"client_id": "cid", "client_secret": "csecret", "refresh_token": "rtok"}), encoding="utf-8")
    from central_brain.runtime.backend import configure_runtime_store

    configure_runtime_store("")
    pipeline.reset_slots(2)


def _gh_handler(state):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer {FAKE_PAT}"
        path = request.url.path
        state["calls"].append(path)
        if state.get("rate_limit_once") and not state.get("limited"):
            state["limited"] = True
            return httpx.Response(429, headers={"retry-after": "3"})
        if path == "/repos/acme/shop":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == "/repos/acme/shop/git/trees/main":
            return httpx.Response(200, json={"truncated": False, "tree": [
                {"path": "README.md", "type": "blob", "sha": state["readme_sha"], "size": 100},
                {"path": "docs/adr/0001-postgres.md", "type": "blob", "sha": "s2", "size": 100},
                {"path": "src/app.py", "type": "blob", "sha": "s3", "size": 100},
                {"path": "docs/logo.png", "type": "blob", "sha": "s4", "size": 100},
                {"path": "docs", "type": "tree", "sha": "t1"},
            ]})
        if path.startswith("/repos/acme/shop/git/blobs/"):
            sha = path.rsplit("/", 1)[-1]
            text = {"s2": "# ADR 1\n\nWe use PostgreSQL 16 with pgvector for all memory storage."}.get(
                sha, state["readme_text"])
            return httpx.Response(200, json={"encoding": "base64", "content": base64.b64encode(text.encode()).decode()})
        return httpx.Response(404)
    return handler


def test_github_adapter_lists_docs_and_backs_off():
    state = {"calls": [], "readme_sha": "s1", "readme_text": "# Shop\n\nThe shop sells handmade tea online.",
             "rate_limit_once": True}
    slept = []
    ad = GitHubAdapter({"repo": "acme/shop"}, "github-pat",
                       client=httpx.Client(transport=httpx.MockTransport(_gh_handler(state))), sleep=slept.append)
    listing = ad.list_changed({}, 200)
    assert sorted(i.external_id for i in listing.items) == ["README.md", "docs/adr/0001-postgres.md"]
    assert slept == [3.0] and listing.complete
    item = ad.load(listing.items[0])
    assert b"PostgreSQL" in item.data or b"tea" in item.data
    assert ad.list_changed({"README.md": "s1", "docs/adr/0001-postgres.md": "s2"}, 200).items == []
    with pytest.raises(ValidationError):
        GitHubAdapter({"repo": "not a repo"}, "github-pat")


def test_github_errors_do_not_leak_token():
    def handler(request):
        return httpx.Response(401, json={"message": "Bad credentials"})

    ad = GitHubAdapter({"repo": "acme/shop", "branch": "main"}, "github-pat",
                       client=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    with pytest.raises(http_api.ApiError) as exc:
        ad.list_changed({}, 10)
    assert FAKE_PAT not in str(exc.value) and "401" in str(exc.value)


def test_github_connector_end_to_end(db, admin_token, monkeypatch):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Shop")
    with pytest.raises(ValidationError):
        db.create_connector(name="gh0", kind="github", project="Shop", config={"repo": "acme/shop"}, actor=admin)
    c = db.create_connector(name="gh", kind="github", project="Shop", config={"repo": "acme/shop"},
                            secret_ref="github-pat", actor=admin, rate_per_min=10000)
    assert c["status"] == "paused" and c["secret_ref"] == "github-pat"
    state = {"calls": [], "readme_sha": "s1", "readme_text": "# Shop\n\nThe shop sells handmade tea online."}
    transport = httpx.MockTransport(_gh_handler(state))
    real_client = httpx.Client

    def fake_client(*a, **kw):
        kw.pop("transport", None)
        return real_client(transport=transport)

    monkeypatch.setattr(httpx, "Client", fake_client)
    out = pipeline.run_connector(db, c["id"])
    assert out["status"] == "done" and out["counts"]["drafted"] == 2
    state["readme_sha"], state["readme_text"] = "s1b", "# Shop\n\nThe shop sells handmade tea and coffee online."
    out2 = pipeline.run_connector(db, c["id"])
    assert out2["counts"]["files"] == 1 and out2["counts"]["drafted"] == 1
    with db.connect() as conn:
        blob = json.dumps([dict(r) for r in conn.execute("SELECT * FROM connectors").fetchall()], default=str)
    assert FAKE_PAT not in blob


def _drive_handler(state):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            body = dict(x.split("=") for x in request.content.decode().split("&"))
            assert body["grant_type"] == "refresh_token" and body["refresh_token"] == "rtok"
            state["token_calls"] += 1
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer at-1"
        q = request.url.params.get("q", "")
        if request.url.path == "/drive/v3/files" and "'FOLDER_ROOT_123'" in q:
            return httpx.Response(200, json={"files": [
                {"id": "doc1aaaaaaaaaa", "name": "Brand voice", "mimeType": "application/vnd.google-apps.document", "version": "7"},
                {"id": "sub1aaaaaaaaaa", "name": "SOPs", "mimeType": "application/vnd.google-apps.folder"},
                {"id": "img1aaaaaaaaaa", "name": "logo.png", "mimeType": "image/png", "version": "1"},
            ]})
        if request.url.path == "/drive/v3/files" and "'sub1aaaaaaaaaa'" in q:
            return httpx.Response(200, json={"files": [
                {"id": "md1aaaaaaaaaaa", "name": "packing.md", "mimeType": "text/markdown", "version": "2", "size": "80"},
            ]})
        if request.url.path == "/drive/v3/files/doc1aaaaaaaaaa/export":
            assert request.url.params["mimeType"] == EXPORTS["application/vnd.google-apps.document"][0]
            return httpx.Response(200, text="Brand voice\n\nOur tone is warm, short and friendly in every post.")
        if request.url.path == "/drive/v3/files/md1aaaaaaaaaaa":
            assert request.url.params["alt"] == "media"
            return httpx.Response(200, text="# Packing\n\nWrap glass jars in two layers of paper.")
        return httpx.Response(404)
    return handler


def test_drive_adapter_exports_and_recurses():
    state = {"token_calls": 0}
    ad = DriveAdapter({"folder_id": "FOLDER_ROOT_123"}, "google-drive.json",
                      client=httpx.Client(transport=httpx.MockTransport(_drive_handler(state))), sleep=lambda s: None)
    listing = ad.list_changed({}, 200)
    assert {i.title for i in listing.items} == {"Brand voice", "SOPs/packing.md"}
    texts = {i.title: ad.load(i).data for i in listing.items}
    assert b"warm" in texts["Brand voice"] and b"glass" in texts["SOPs/packing.md"]
    assert state["token_calls"] == 1
    with pytest.raises(ValidationError):
        DriveAdapter({"folder_id": "bad id!"}, "google-drive.json")


def test_drive_bad_secret_json(tmp_path):
    (tmp_path / "secrets" / "broken.json").write_text("not json", encoding="utf-8")
    ad = DriveAdapter({"folder_id": "FOLDER_ROOT_123"}, "broken.json",
                      client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    with pytest.raises(ValidationError):
        ad.list_changed({}, 10)


def test_ui_creates_github_connector_paused(db, admin_token):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    db.create_project("Shop")
    configure(db=db)
    h = {"Authorization": f"Bearer {admin_token}"}
    with TestClient(create_app(db=db)) as client:
        r = client.post("/admin/connectors", data={"kind": "github", "name": "gh-ui", "source": "acme/shop",
                                                   "project": "Shop", "secret_ref": "github-pat"},
                        headers=h, follow_redirects=False)
        assert r.status_code == 303 and "error" not in r.headers["location"]
        c = [x for x in db.list_connectors() if x["name"] == "gh-ui"][0]
        assert c["kind"] == "github" and c["status"] == "paused"
        page = client.get(f"/connectors/{c['id']}", headers=h).text
        assert "present" in page and FAKE_PAT not in page
        bad = client.post("/admin/connectors", data={"kind": "gdrive", "name": "gd", "source": "x",
                                                     "project": "Shop", "secret_ref": "google-drive.json"},
                          headers=h, follow_redirects=False)
        assert "error=" in bad.headers["location"]
