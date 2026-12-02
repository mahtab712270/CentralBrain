"""Run Graphify in a locked-down subprocess and convert its graph.json into whitelisted entities and edges.

Only these node fields are read: id, label, source_file, source_location, type, file_type, _callable,
_callable_class and metadata.{kind, namespace, signature}. Everything else (including unresolved call details,
hyperedges and token counts) is ignored, so a Graphify upgrade cannot add fields to the payload.
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from code_indexer import GRAPHIFY_PIN

GUARD_DIR = Path(__file__).resolve().parent / "guard"
CLOUD_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY",
              "MISTRAL_API_KEY", "AZURE_OPENAI_API_KEY", "OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "XAI_API_KEY")
EDGE_MAP = {"imports": "depends_on", "method": "contains", "dispatches_to": "calls"}
EDGE_KEEP = frozenset({"contains", "defines", "inherits", "implements", "calls", "references", "depends_on"})
CONF = frozenset({"EXTRACTED", "INFERRED", "AMBIGUOUS"})


class GraphifyError(RuntimeError):
    pass


def check_backend(env: dict[str, str] | None = None) -> None:
    """Refuse to run if the caller asked Graphify for an LLM backend. Cloud keys are never passed on anyway."""
    env = dict(os.environ if env is None else env)
    backend = (env.get("GRAPHIFY_BACKEND") or "none").strip().lower()
    if backend != "none":
        raise GraphifyError(f"GRAPHIFY_BACKEND={backend!r} is not allowed; the indexer only runs with no LLM backend")


def find_graphify(explicit: str | None = None) -> Path:
    cands = [explicit] if explicit else []
    bindir = Path(sys.executable).parent
    cands += [str(bindir / "graphify"), str(bindir / "graphify.exe"), shutil.which("graphify") or ""]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    raise GraphifyError(f"graphify not found; install requirements-indexer.txt (graphifyy=={GRAPHIFY_PIN})")


def scrubbed_env(graphify: Path, home: Path) -> dict[str, str]:
    """Minimal environment: PATH = the indexer venv only (so no git), no cloud keys, no proxies, guard on."""
    env = {
        "PATH": str(graphify.parent),
        "HOME": str(home), "USERPROFILE": str(home),
        "GRAPHIFY_BACKEND": "none",
        "PYTHONPATH": str(GUARD_DIR),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "*",
    }
    for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if os.environ.get("CB_INDEXER_GUARD_LOG"):
        env["CB_INDEXER_GUARD_LOG"] = os.environ["CB_INDEXER_GUARD_LOG"]
    assert not any(k in env for k in CLOUD_KEYS)
    return env


def run_graphify(src_parent: Path, name: str, *, graphify: Path | None = None, timeout: int = 3600) -> tuple[dict, float]:
    """Run ``graphify update <name> --no-cluster`` with cwd ``src_parent``; returns (graph, seconds)."""
    check_backend()
    exe = graphify or find_graphify()
    home = src_parent.parent / "home"
    home.mkdir(parents=True, exist_ok=True)
    t = time.time()
    proc = subprocess.run([str(exe), "update", name, "--no-cluster"], cwd=src_parent, env=scrubbed_env(exe, home),
                          capture_output=True, text=True, timeout=timeout)
    secs = time.time() - t
    out = src_parent / name / "graphify-out" / "graph.json"
    if proc.returncode != 0 or not out.is_file():
        tail = (proc.stderr or proc.stdout or "")[-400:]
        raise GraphifyError(f"graphify failed (exit {proc.returncode}): {tail}")
    return json.loads(out.read_text("utf-8")), secs


def _md(n: dict[str, Any]) -> dict[str, Any]:
    m = n.get("metadata")
    if isinstance(m, str):
        try:
            m = ast.literal_eval(m)
        except (ValueError, SyntaxError):
            return {}
    return m if isinstance(m, dict) else {}


def _true(v: Any) -> bool:
    return v is True or v == "True"


def derive_kind(n: dict[str, Any], decl_line: str) -> str:
    sf = str(n.get("source_file") or "")
    lab = str(n.get("label") or "")
    m = _md(n)
    if _true(n.get("_callable_class")):
        t = f" {decl_line} "
        for kw, k in ((" interface ", "interface"), (" struct ", "struct"), (" enum ", "enum"), (" record ", "record")):
            if kw in t:
                return k
        return "class"
    if _true(n.get("_callable")) or m.get("kind") in ("constructor", "operator", "indexer"):
        return "method"
    if m.get("kind") == "csharp_namespace" or n.get("type") == "namespace":
        return "namespace"
    if sf and (sf == lab or sf.endswith("/" + lab)):
        return "file"
    if n.get("type") == "external" or n.get("file_type") == "concept" or not sf:
        return "external"
    if sf.lower().endswith((".cshtml", ".razor", ".vbhtml")):
        return "view"
    return "property"


def convert(graph: dict[str, Any], src_parent: Path, *, include_views: bool = False) -> tuple[dict[str, dict], list[dict]]:
    """Graphify node-link graph -> ({key: entity}, [edge]). Keys are ``gfy:<id>`` (stable across runs)."""
    lines: dict[str, list[str]] = {}

    def decl(sf: str, ln: int | None) -> str:
        if not ln or not sf:
            return ""
        if sf not in lines:
            p = src_parent / sf
            try:
                lines[sf] = p.read_text("utf-8", "replace").splitlines()
            except OSError:
                lines[sf] = []
        L = lines[sf]
        # keyword probe only; the text itself never leaves this function
        return L[ln - 1] if 0 < ln <= len(L) else ""

    ents: dict[str, dict] = {}
    for n in graph.get("nodes") or []:
        nid = str(n.get("id") or "")
        if not nid:
            continue
        sf = str(n.get("source_file") or "").replace("\\", "/")
        loc = str(n.get("source_location") or "")
        ln = int(loc[1:]) if loc.startswith("L") and loc[1:].isdigit() else None
        kind = derive_kind({**n, "source_file": sf}, decl(sf, ln))
        if kind == "view" and not include_views:
            continue
        m = _md(n)
        e: dict[str, Any] = {"key": "gfy:" + nid, "name": str(n.get("label") or nid)[:256], "kind": kind,
                             "path": sf, "line": ln}
        if m.get("signature"):
            e["signature"] = str(m["signature"])[:300]
        if m.get("namespace"):
            e["attrs"] = {"namespace": str(m["namespace"])[:300]}
        ents[e["key"]] = e
    edges: list[dict] = []
    for x in graph.get("links") or graph.get("edges") or []:
        s, d = "gfy:" + str(x.get("source") or ""), "gfy:" + str(x.get("target") or "")
        if s not in ents or d not in ents:
            continue
        rel = str(x.get("relation") or "")
        kind = EDGE_MAP.get(rel, rel)
        attrs: dict[str, Any] = {}
        if kind not in EDGE_KEEP:
            kind, attrs = "relates_to", {"relation": rel[:60]}
        conf = str(x.get("confidence") or "EXTRACTED").upper()
        e2: dict[str, Any] = {"src": s, "dst": d, "kind": kind, "confidence_label": conf if conf in CONF else "AMBIGUOUS"}
        if attrs:
            e2["attrs"] = attrs
        score = x.get("confidence_score")
        if isinstance(score, (int, float)) and 0 <= score <= 1:
            e2["confidence"] = float(score)
        edges.append(e2)
    return ents, edges
