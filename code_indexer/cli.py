"""``python -m code_indexer index <dir> --space X --source Y [--out payload.json] [--push URL]``.

Prints counts only. A token for --push is read from --token-file or CENTRALBRAIN_TOKEN and is never printed.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

from code_indexer import __version__, enrichers, graphify_adapter, payload, workspace

SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def default_work(space: str, source: str) -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "centralbrain-indexer" / f"{SAFE.sub('_', space)}__{SAFE.sub('_', source)}"


def build(root: Path, *, work: Path, include_views: bool = False, excludes: tuple[str, ...] = (),
          incremental: bool = False, graph: dict[str, Any] | None = None, graphify: Path | None = None,
          with_communities: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    """Index ``root``; returns (payload, stats). ``graph`` lets tests inject a Graphify graph.json."""
    root = root.resolve()
    name = SAFE.sub("_", root.name) or "src"
    prefix = name + "/"
    t0 = time.time()
    fs = workspace.scan(root, include_views=include_views, excludes=excludes)
    files = fs.all
    snap = workspace.snapshot_id(files)
    manifest_path = work / "manifest.json"
    old = workspace.load_manifest(manifest_path) if incremental else None
    mode = "incremental" if old is not None else "full"
    changes = workspace.diff(old or {}, files, prefix)
    stats: dict[str, Any] = {"code_files": len(fs.code), "meta_files": len(fs.meta), "skipped": fs.skipped,
                             "mode": mode, "snapshot_id": snap}
    src_parent = work / "src"
    if graph is None:
        stats["mirror"] = workspace.mirror(fs, src_parent / name)
        graph, stats["graphify_s"] = graphify_adapter.run_graphify(src_parent, name, graphify=graphify)
        stats["graphify_s"] = round(stats["graphify_s"], 1)
        base = src_parent
    else:
        base = root.parent
    ents, edges = graphify_adapter.convert(graph, base, include_views=include_views)
    enr = enrichers.run_all(root, sorted(fs.code), sorted(fs.meta))
    stats["enricher_errors"] = len(enr["errors"])
    merged = payload.merge(ents, edges, enr, prefix)
    p = payload.finalize(merged, files=files, prefix=prefix, snap=snap, mode=mode, changes=changes,
                         with_communities=with_communities and mode == "full")
    stats.update({"entities": len(p["entities"]), "edges": len(p["edges"]), "communities": len(p["communities"]),
                  "file_changes": len(changes), "kinds": dict(Counter(e["kind"] for e in p["entities"]).most_common()),
                  "seconds": round(time.time() - t0, 1)})
    return p, {**stats, "_files": files}


def push(url: str, space: str, source: str, body: bytes, token: str, timeout: int = 300) -> dict[str, Any]:
    target = f"{url.rstrip('/')}/api/code-graph/{urllib.parse.quote(space)}/ingest?source={urllib.parse.quote(source)}"
    req = urllib.request.Request(target, data=gzip.compress(body), method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Content-Encoding": "gzip",
        "User-Agent": f"centralbrain-code-indexer/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - URL given by the operator
            return dict(json.loads(r.read().decode("utf-8")))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise SystemExit(f"push failed: HTTP {exc.code}: {detail}") from None


def _token(args: argparse.Namespace) -> str:
    if args.token_file:
        return Path(args.token_file).read_text("utf-8").strip()
    tok = os.environ.get("CENTRALBRAIN_TOKEN", "").strip()
    if not tok:
        raise SystemExit("--push needs --token-file or CENTRALBRAIN_TOKEN")
    return tok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="code_indexer", description="Index a codebase into a CentralBrain code graph")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ix = sub.add_parser("index", help="index a folder")
    ix.add_argument("root", type=Path)
    ix.add_argument("--space", required=True)
    ix.add_argument("--source", required=True, help="source name inside the space, e.g. acme-web")
    ix.add_argument("--out", type=Path, help="write the payload here (no upload)")
    ix.add_argument("--push", metavar="URL", help="upload to this CentralBrain, e.g. http://127.0.0.1:8765")
    ix.add_argument("--token-file", help="file holding an API token with write on the space")
    ix.add_argument("--incremental", action="store_true", help="send only files changed since the last successful run")
    ix.add_argument("--include-views", action="store_true", help="also index .cshtml/.razor views (off by default)")
    ix.add_argument("--exclude", action="append", default=[], help="extra glob to skip (repeatable)")
    ix.add_argument("--work", type=Path, help="work folder (mirror, Graphify cache, manifest)")
    ix.add_argument("--graphify", type=Path, help="path to the graphify executable")
    args = ap.parse_args(argv)
    if not args.out and not args.push:
        ap.error("give --out and/or --push")
    if not args.root.is_dir():
        ap.error(f"not a folder: {args.root}")
    work = args.work or default_work(args.space, args.source)
    p, stats = build(args.root, work=work, include_views=args.include_views, excludes=tuple(args.exclude),
                     incremental=args.incremental, graphify=args.graphify)
    files = stats.pop("_files")
    body = json.dumps(p, separators=(",", ":")).encode("utf-8")
    stats["payload_bytes"] = len(body)
    if args.out:
        args.out.write_bytes(body)
    if args.push:
        res = push(args.push, args.space, args.source, body, _token(args))
        stats["server"] = res.get("counts", res)
    workspace.save_manifest(work / "manifest.json", files, p["snapshot_id"])
    print("CODE_INDEX " + json.dumps(stats, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
