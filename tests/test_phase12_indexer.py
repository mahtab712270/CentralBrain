"""Phase 12.2: client code indexer (Graphify adapter + enrichers + manifest + CLI), structure only."""

from __future__ import annotations

import gzip
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from central_brain import rbac
from central_brain.db.code_graph import validate_payload

pytest.importorskip("tree_sitter_c_sharp")

from code_indexer import cli, graphify_adapter, workspace  # noqa: E402

FIX = pathlib.Path(__file__).parent / "fixtures" / "graphify"
DUMMY_SECRETS = ("G0DummyPass", "G0WebCfgPass", "G0SMS-TOKEN", "G0ENVSECRET", "G0INLINEKEY", "G0CONSTSECRET",
                 "G0DUMMYJWTKEY", "G0DUMMY-SMTP-KEY")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CENTRALBRAIN_RBAC_MODE", "enforce")
    monkeypatch.setenv("MEMORY_PROPOSE_ON_SAVE", "false")
    monkeypatch.setenv("CENTRALBRAIN_EMBED_PREWARM", "false")
    monkeypatch.setenv("CENTRALBRAIN_CONNECTOR_SCHEDULER", "off")
    monkeypatch.delenv("GRAPHIFY_BACKEND", raising=False)
    yield
    rbac.reset_denial_cache()
    rbac.set_bot_guard(None)


def golden_graph() -> dict:
    return json.loads((FIX / "SecretsFx.graph.json").read_text(encoding="utf-8"))


def fixture_copy(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "SecretsFx"
    shutil.copytree(FIX / "SecretsFx", root)
    return root


def build(root: pathlib.Path, work: pathlib.Path, **kw):
    p, st = cli.build(root, work=work, graph=golden_graph(), **kw)
    return p, st


def by_kind(p: dict, kind: str) -> list[dict]:
    return [e for e in p["entities"] if e["kind"] == kind]


def edges_of(p: dict, kind: str) -> list[tuple[str, str]]:
    names = {e["key"]: e["name"] for e in p["entities"]}
    return [(names[x["src"]], names[x["dst"]]) for x in p["edges"] if x["kind"] == kind]


def test_contract_on_golden_graph(tmp_path):
    p, st = build(fixture_copy(tmp_path), tmp_path / "w")
    assert p["format"] == "centralbrain.code-graph/1" and p["mode"] == "full"
    assert st["enricher_errors"] == 0
    (ctrl,) = by_kind(p, "controller")
    assert ctrl["key"].startswith("gfy:") and ctrl["name"] == "AccountController"  # promoted, not duplicated
    assert not [e for e in by_kind(p, "class") if e["name"] == "AccountController"]
    (ctx,) = by_kind(p, "db_context")
    assert ctx["name"] == "FxEntities"
    eps = {e["attrs"]["route"]: e["attrs"] for e in by_kind(p, "api_endpoint")}
    assert eps["Account/Login"]["verbs"] == ["POST"] and eps["Account/Login"]["authorize"] is False
    assert eps["account/profile"]["route_source"] == "attribute" and eps["account/profile"]["authorize"] is True
    assert ("AccountController", "FxEntities") in edges_of(p, "uses")
    assert ("AccountController", "IUserService") in edges_of(p, "injects")
    assert ("Customer", "tbl_customer") in edges_of(p, "maps_to")
    assert ("FxEntities", "Customer") in edges_of(p, "maps_to")
    assert len(edges_of(p, "exposes")) == 2
    handlers = [x for x in p["edges"] if x.get("attrs", {}).get("role") == "handler"]
    assert len(handlers) == 2
    keys = {e["name"] for e in by_kind(p, "config_key")}
    assert {"Jwt:Key", "Smtp:ApiKey", "appSettings:SmsGatewayToken", "connectionStrings:LiveEntities",
            "PAYMENT_SECRET"} <= keys
    assert p["communities"] and all(c["god_nodes"] for c in p["communities"])
    # every entity carries a content hash; ids are stable across runs
    assert all(e.get("hash") for e in p["entities"])
    p2, _ = build(tmp_path / "SecretsFx", tmp_path / "w2")
    assert [e["key"] for e in p["entities"]] == [e["key"] for e in p2["entities"]]


def test_payload_never_carries_values_or_bodies(tmp_path):
    p, _ = build(fixture_copy(tmp_path), tmp_path / "w")
    raw = json.dumps(p)
    assert not any(s in raw for s in DUMMY_SECRETS)
    assert "base(" not in raw and "return View" not in raw
    allowed = {"key", "name", "kind", "path", "line", "signature", "attrs", "hash"}
    assert all(set(e) <= allowed for e in p["entities"])
    v = validate_payload(p)  # the server accepts it as-is
    assert v["rejected"]["secret"] == 0 and v["rejected"]["bad_kind"] == 0 and len(v["entities"]) == len(p["entities"])


def test_views_excluded_by_default_and_scan_rules(tmp_path):
    root = fixture_copy(tmp_path)
    (root / "Views" / "Home").mkdir(parents=True)
    (root / "Views" / "Home" / "Index.cshtml").write_text("@model X\n<p>@ViewBag.Secret</p>", "utf-8")
    for d in ("bin", "obj", "node_modules"):
        (root / d).mkdir()
        (root / d / "x.cs").write_text("class Gen {}", "utf-8")
    (root / "Scripts").mkdir()
    (root / "Scripts" / "app.min.js").write_text("var a=1", "utf-8")
    (root / "Scripts" / "site.js").write_text("function a(){}", "utf-8")
    fs = workspace.scan(root)
    assert "Views/Home/Index.cshtml" not in fs.code and fs.skipped.get("view") == 1
    assert not any(r.startswith(("bin/", "obj/", "node_modules/")) for r in fs.code)
    assert "Scripts/site.js" in fs.code and "Scripts/app.min.js" not in fs.code
    assert set(fs.meta) == {"Web.config", "appsettings.json", ".env.example"}
    assert "Views/Home/Index.cshtml" in workspace.scan(root, include_views=True).code
    assert "Scripts/site.js" not in workspace.scan(root, excludes=("*/Scripts/*",)).code


def test_mirror_holds_code_only(tmp_path):
    root = fixture_copy(tmp_path)
    fs = workspace.scan(root)
    dest = tmp_path / "m" / "SecretsFx"
    assert workspace.mirror(fs, dest)["copied"] == 2
    copied = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())
    assert copied == ["Controllers/AccountController.cs", "Data/FxEntities.cs"]  # never config files
    (root / "Data" / "FxEntities.cs").unlink()
    st = workspace.mirror(workspace.scan(root), dest)
    assert st["deleted"] == 1 and st["kept"] == 1


def test_incremental_manifest_and_ingest(db, admin_token, tmp_path):
    admin = db.get_user_by_token(admin_token)
    db.create_project("Acme")
    root = fixture_copy(tmp_path)
    work = tmp_path / "w"
    p, st = build(root, work, incremental=True)
    assert p["mode"] == "full" and len(p["file_changes"]) == 5  # no manifest yet
    workspace.save_manifest(work / "manifest.json", st["_files"], p["snapshot_id"])
    first = db.code_ingest("Acme", "fx", p, actor=admin)["counts"]
    p0, _ = build(root, work, incremental=True)
    assert p0["mode"] == "incremental" and p0["file_changes"] == [] and p0["entities"] == []
    ctl = root / "Controllers" / "AccountController.cs"
    ctl.write_text(ctl.read_text("utf-8") + "\n// edited\n", "utf-8")
    p1, _ = build(root, work, incremental=True)
    assert p1["mode"] == "incremental"
    assert p1["file_changes"] == [{"path": "SecretsFx/Controllers/AccountController.cs", "change": "modified",
                                   "old_hash": p1["file_changes"][0]["old_hash"], "new_hash": p1["file_changes"][0]["new_hash"]}]
    paths = {e["path"] for e in p1["entities"] if e["path"]}
    assert "SecretsFx/Controllers/AccountController.cs" in paths and len(p1["entities"]) < len(p["entities"])
    c = db.code_ingest("Acme", "fx", p1, actor=admin)["counts"]
    assert c["entities_removed"] == 0 and c["entities_added"] == 0 and c["entities_changed"] >= 1
    st2 = db.code_source_status("Acme", user=admin)["sources"][0]
    assert st2["entity_total"] == first["entities"]


def test_dependencies_and_edmx(tmp_path):
    root = tmp_path / "App"
    (root / "Web").mkdir(parents=True)
    (root / "Web" / "Web.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk.Web"><ItemGroup>'
        '<PackageReference Include="Dapper" Version="2.1.35" />'
        '<ProjectReference Include="..\\Lib\\Lib.csproj" /></ItemGroup></Project>', "utf-8")
    (root / "Lib").mkdir()
    (root / "Lib" / "Lib.csproj").write_text('<Project><ItemGroup /></Project>', "utf-8")
    (root / "Lib" / "packages.config").write_text(
        '<?xml version="1.0"?><packages><package id="EntityFramework" version="6.4.4" /></packages>', "utf-8")
    (root / "Lib" / "Model.edmx").write_text(
        '<edmx:Edmx xmlns:edmx="http://schemas.microsoft.com/ado/2009/11/edmx"><edmx:Runtime><edmx:Mappings>'
        '<Mapping xmlns="http://schemas.microsoft.com/ado/2009/11/mapping/cs">'
        '<EntityContainerMapping CdmEntityContainer="LiveEntities">'
        '<EntitySetMapping Name="Orders"><EntityTypeMapping TypeName="LiveModel.Order">'
        '<MappingFragment StoreEntitySet="tbl_order" /></EntityTypeMapping></EntitySetMapping>'
        '<FunctionImportMapping FunctionImportName="GetTotals" FunctionName="LiveModel.Store.sp_get_totals" />'
        '</EntityContainerMapping></Mapping></edmx:Mappings></edmx:Runtime></edmx:Edmx>', "utf-8")
    (root / "Lib" / "Ctx.cs").write_text(
        "namespace Lib { public partial class LiveEntities : System.Data.Entity.DbContext { } public class Order { } }",
        "utf-8")
    graph = {"nodes": [], "links": []}
    p, st = cli.build(root, work=tmp_path / "w", graph=graph)
    assert st["enricher_errors"] == 0
    deps = {e["name"] for e in by_kind(p, "dependency")}
    assert deps == {"Dapper", "EntityFramework"}
    vers = {x["attrs"].get("version") for x in p["edges"] if x["kind"] == "depends_on" and "version" in x.get("attrs", {})}
    assert vers == {"2.1.35", "6.4.4"}
    assert ("Web.csproj", "Lib.csproj") in edges_of(p, "depends_on")
    maps = edges_of(p, "maps_to")
    assert ("Order", "tbl_order") in maps and ("LiveEntities", "sp_get_totals") in maps


def test_guard_blocks_git_and_network(tmp_path):
    code = ("import socket, subprocess\n"
            "r = []\n"
            "try:\n    subprocess.run(['git', '--version'])\nexcept RuntimeError as e:\n    r.append('git-blocked')\n"
            "try:\n    socket.create_connection(('127.0.0.1', 9), timeout=1)\nexcept OSError as e:\n    r.append('net-blocked:' + str(e)[:40])\n"
            "print(r)\n")
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(graphify_adapter.GUARD_DIR)}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60).stdout
    assert "git-blocked" in out and "net-blocked:centralbrain indexer guard" in out


def test_backend_guard_and_scrubbed_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPHIFY_BACKEND", "openai")
    with pytest.raises(graphify_adapter.GraphifyError):
        graphify_adapter.check_backend()
    monkeypatch.setenv("GRAPHIFY_BACKEND", "none")
    graphify_adapter.check_backend()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-not-real")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    fake = tmp_path / "venv" / "bin" / "graphify"
    env = graphify_adapter.scrubbed_env(fake, tmp_path / "home")
    assert env["PATH"] == str(fake.parent) and env["GRAPHIFY_BACKEND"] == "none"
    assert not any(k in env for k in graphify_adapter.CLOUD_KEYS) and "HTTPS_PROXY" not in env
    assert "sk-dummy-not-real" not in json.dumps(env)


def test_cli_out_and_push_never_prints_token(tmp_path, monkeypatch, capsys):
    root = fixture_copy(tmp_path)
    monkeypatch.setattr(graphify_adapter, "run_graphify", lambda *a, **k: (golden_graph(), 0.1))
    got: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            got["auth"] = self.headers.get("Authorization")
            got["enc"] = self.headers.get("Content-Encoding")
            got["path"] = self.path
            got["body"] = json.loads(gzip.decompress(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(201)
            self.end_headers()
            self.wfile.write(json.dumps({"counts": {"entities": len(got["body"]["entities"])}}).encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    tok = tmp_path / "tok"
    tok.write_text("cb_dummy_token_value_123\n", "utf-8")
    out = tmp_path / "p.json"
    rc = cli.main(["index", str(root), "--space", "Acme", "--source", "fx", "--out", str(out), "--push",
                   f"http://127.0.0.1:{srv.server_port}", "--token-file", str(tok), "--work", str(tmp_path / "w")])
    srv.server_close()
    printed = capsys.readouterr().out
    assert rc == 0 and "CODE_INDEX" in printed and "cb_dummy_token_value_123" not in printed
    assert got["auth"] == "Bearer cb_dummy_token_value_123" and got["enc"] == "gzip"
    assert got["path"] == "/api/code-graph/Acme/ingest?source=fx"
    assert json.loads(out.read_text("utf-8"))["snapshot_id"] == got["body"]["snapshot_id"]
    assert (tmp_path / "w" / "manifest.json").is_file()


def test_http_ingest_accepts_gzip_and_refuses_bombs(db, admin_token, tmp_path):
    from central_brain.server import create_app
    from central_brain.tools.runtime import configure
    from starlette.testclient import TestClient

    configure(db=db)
    db.create_project("Acme")
    p, _ = build(fixture_copy(tmp_path), tmp_path / "w")
    h = {"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json", "Content-Encoding": "gzip"}
    with TestClient(create_app(db=db)) as client:
        r = client.post("/api/code-graph/Acme/ingest?source=fx", content=gzip.compress(json.dumps(p).encode()), headers=h)
        assert r.status_code == 201 and r.json()["counts"]["entities"] == len(p["entities"])
        bomb = gzip.compress(b" " * (65 * 1024 * 1024))
        assert client.post("/api/code-graph/Acme/ingest?source=fx", content=bomb, headers=h).status_code == 413
        assert client.post("/api/code-graph/Acme/ingest?source=fx", content=b"not gzip", headers=h).status_code == 400


@pytest.mark.skipif(not (shutil.which("graphify") or os.environ.get("CB_GRAPHIFY")), reason="graphify not installed")
def test_real_graphify_matches_golden_ids(tmp_path):
    exe = pathlib.Path(os.environ.get("CB_GRAPHIFY") or shutil.which("graphify") or "")
    root = fixture_copy(tmp_path)
    p, st = cli.build(root, work=tmp_path / "w", graphify=exe)
    gold = {"gfy:" + n["id"] for n in golden_graph()["nodes"]}
    got = {e["key"] for e in p["entities"] if e["key"].startswith("gfy:")}
    assert gold <= got and st["mirror"]["copied"] == 2
    assert not any(s in json.dumps(p) for s in DUMMY_SECRETS)


def test_indexer_never_in_server_images():
    repo = pathlib.Path(__file__).resolve().parents[1]
    for df in (repo / "Dockerfile", repo / "docker-allinone" / "Dockerfile"):
        text = df.read_text("utf-8")
        assert "code_indexer" not in text and "requirements-indexer" not in text and "graphify" not in text.lower()
    ignore = (repo / ".dockerignore").read_text("utf-8").split()
    assert "code_indexer/" in ignore and "requirements-indexer.txt" in ignore
    assert "graphifyy" not in (repo / "requirements.txt").read_text("utf-8")


def test_indexer_output_matches_committed_snapshot(tmp_path):
    """Contract snapshot used by the 12.3 read tests; regenerate deliberately if the indexer changes."""
    p, _ = build(fixture_copy(tmp_path), tmp_path / "w")
    snap = json.loads((FIX / "SecretsFx.indexed.json").read_text("utf-8"))

    def strip(x: dict) -> dict:  # file hashes depend on checkout line endings (CRLF on Windows)
        x = json.loads(json.dumps(x, sort_keys=True))
        x.pop("snapshot_id")
        for e in x["entities"]:
            e.pop("hash", None)
        for c in x["file_changes"]:
            c.pop("new_hash", None)
            c.pop("old_hash", None)
        return x

    assert strip(p) == strip(snap)
