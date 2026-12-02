"""Merge Graphify entities with enricher facts into one ``centralbrain.code-graph/1`` payload."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from typing import Any

from code_indexer import GRAPHIFY_PIN, PAYLOAD_FORMAT, __version__

TYPE_KINDS = ("class", "interface", "struct", "record", "enum", "controller", "db_context")


def _h(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:16]


class Builder:
    def __init__(self, ents: dict[str, dict], edges: list[dict], prefix: str) -> None:
        self.ents, self.edges, self.prefix = ents, edges, prefix
        self.by_path_name: dict[tuple[str, str], str] = {}
        self.by_name: dict[str, list[str]] = defaultdict(list)
        for k, e in ents.items():
            if e["kind"] in TYPE_KINDS:
                self.by_path_name.setdefault((e["path"], e["name"]), k)
                self.by_name[e["name"]].append(k)

    def p(self, rel: str) -> str:
        return self.prefix + rel if rel else ""

    def add(self, key: str, name: str, kind: str, path: str = "", line: int | None = None,
            attrs: dict[str, Any] | None = None) -> str:
        e = self.ents.get(key)
        if e is None:
            e = self.ents[key] = {"key": key, "name": name[:256], "kind": kind, "path": path, "line": line}
        if attrs:
            e.setdefault("attrs", {}).update({k: v for k, v in attrs.items() if v not in (None, "", [])})
        return key

    def edge(self, src: str, dst: str, kind: str, attrs: dict[str, Any] | None = None, label: str = "EXTRACTED") -> None:
        e: dict[str, Any] = {"src": src, "dst": dst, "kind": kind, "confidence_label": label}
        if attrs:
            e["attrs"] = {k: v for k, v in attrs.items() if v not in (None, "")}
        self.edges.append(e)

    def type_key(self, simple: str, *, path: str = "", kind: str = "class") -> str:
        """Resolve a type by (path, name), then by a unique name; otherwise an external placeholder."""
        if path and (path, simple) in self.by_path_name:
            return self.by_path_name[(path, simple)]
        cands = self.by_name.get(simple) or []
        if len(cands) == 1:
            return cands[0]
        return self.add("enr:type:" + simple, simple, "external", attrs={"ambiguous": len(cands) > 1} if cands else None)

    def promote(self, qn: str, rel: str, kind: str, attrs: dict[str, Any]) -> str:
        simple = qn.split(".")[-1]
        path = self.p(rel)
        key = self.by_path_name.get((path, simple)) or self.add(f"enr:{kind}:{qn}", simple, kind, path)
        self.ents[key]["kind"] = kind
        self.add(key, simple, kind, attrs={**attrs, "qualified": qn})
        self.by_name.setdefault(simple, [])
        if key not in self.by_name[simple]:
            self.by_name[simple].append(key)
        self.by_path_name[(path, simple)] = key
        return key


def merge(ents: dict[str, dict], edges: list[dict], enr: dict[str, list[Any]], prefix: str) -> dict[str, Any]:
    b = Builder(ents, edges, prefix)
    ctx_by_name: dict[str, str] = {}
    for x in enr["entities"]:
        if x["kind"] == "db_context":
            ctx_by_name[x["name"]] = b.promote(x["qn"], x["path"], "db_context", {})
        elif x["kind"] == "controller":
            b.promote(x["qn"], x["path"], "controller",
                      {"api": bool(x.get("api")), "area": x.get("area") or "", "filters": x.get("filters") or []})
    for x in enr["entities"]:
        if x["kind"] == "config_key":
            f = b.add("enr:file:" + b.p(x["path"]), x["path"].rsplit("/", 1)[-1], "file", b.p(x["path"]))
            k = b.add(f"enr:config_key:{b.p(x['path'])}:{x['qn']}", x["qn"], "config_key", b.p(x["path"]))
            b.edge(f, k, "defines")
        elif x["kind"] == "project_file":
            b.add("enr:file:" + b.p(x["path"]), x["path"].rsplit("/", 1)[-1], "file", b.p(x["path"]), attrs={"project": True})
    proj_by_base = {e["name"].lower(): k for k, e in b.ents.items() if k.startswith("enr:file:") and e.get("attrs", {}).get("project")}
    seen_ep: Counter[str] = Counter()
    methods: dict[tuple[str, str], list[str]] = defaultdict(list)
    for k, e in b.ents.items():
        if e["kind"] == "method":
            methods[(e["path"], e["name"])].append(k)
    for x in enr["endpoints"]:
        ctrl = b.type_key(x["controller"].split(".")[-1], path=b.p(x["path"]))
        base = f"enr:api_endpoint:{x['controller']}.{x['action']}:{'|'.join(x['verbs'])}:{x['route']}"
        seen_ep[base] += 1
        key = base if seen_ep[base] == 1 else f"{base}#{seen_ep[base]}"
        b.add(key, f"{'|'.join(x['verbs'])} {x['route']}", "api_endpoint", b.p(x["path"]), x["line"],
              {"verbs": x["verbs"], "route": x["route"], "route_source": x["route_source"], "authorize": x["authorize"],
               "action": x["action"], "filters": x.get("filters") or []})
        b.edge(ctrl, key, "exposes")
        cls = x["controller"].split(".")[-1]
        handler = next((k for k in methods.get((b.p(x["path"]), f"{cls}.{x['action']}()"), [])
                        if b.ents[k].get("line") and abs(b.ents[k]["line"] - x["line"]) <= 10), None)
        if handler:
            b.edge(key, handler, "references", {"role": "handler"})
    for x in enr["edges"]:
        k = x["kind"]
        if k == "maps_to":
            dst = x["dst"]
            if dst.startswith(("table:", "proc:")):
                kd = "db_table" if dst.startswith("table:") else "db_procedure"
                name = dst.split(":", 1)[1]
                d = b.add(f"enr:{kd}:{name}", name, kd)
            else:
                d = b.type_key(dst)
            if x.get("via") == "edmx" and dst.startswith("proc:"):
                s = ctx_by_name.get(x.get("context") or "") or b.type_key(x.get("context") or "EdmxContainer")
                b.edge(s, d, "maps_to", {"via": "edmx", "function": x["src"][:120]})
            else:
                src = x["src"]
                ctx = ctx_by_name.get(src.split(".")[-1]) if x.get("via") == "DbSet" else None
                b.edge(ctx or b.type_key(src.split(".")[-1], path=b.p(x.get("path", ""))), d, "maps_to", {"via": x.get("via")})
        elif k == "injects":
            s = b.type_key(x["src"].split(".")[-1], path=b.p(x["path"]))
            b.edge(s, b.type_key(x["dst"], kind="interface"), "injects")
        elif k == "binds":
            b.edge(b.type_key(x["src"]), b.type_key(x["dst"]), "binds", {"lifetime": x.get("lifetime")})
        elif k == "dependency":
            d = b.add("enr:dependency:" + x["dst"].lower(), x["dst"], "dependency")
            b.edge("enr:file:" + b.p(x["src"]), d, "depends_on", {"version": x.get("version")})
        elif k == "project_ref":
            proj = proj_by_base.get(x["dst"].lower())
            if proj:
                b.edge("enr:file:" + b.p(x["src"]), proj, "depends_on", {"via": "ProjectReference"})
    for u in enr["uses"]:
        used = ctx_by_name.get(u["dst"])
        if used:
            b.edge(b.type_key(u["src"].split(".")[-1], path=b.p(u["path"])), used, "uses", {"via": u["via"]})
    return {"entities": b.ents, "edges": b.edges}


def communities(ents: dict[str, dict], edges: list[dict], *, max_n: int = 2000) -> list[dict[str, Any]]:
    try:
        import networkx as nx
    except ImportError:
        return []
    g = nx.Graph()
    for e in edges:
        if e["src"] in ents and e["dst"] in ents and ents[e["src"]]["kind"] != "external" and ents[e["dst"]]["kind"] != "external":
            g.add_edge(e["src"], e["dst"])
    if g.number_of_nodes() == 0:
        return []
    parts = nx.community.louvain_communities(g, seed=42)
    out = []
    deg = dict(g.degree())
    for members in sorted(parts, key=len, reverse=True)[:max_n]:
        if len(members) < 3:
            continue
        typed = [m for m in members if ents[m]["kind"] in TYPE_KINDS] or list(members)
        gods = sorted(typed, key=lambda m: (-deg.get(m, 0), m))[:5]
        nss = Counter((ents[m].get("attrs") or {}).get("namespace") for m in members if (ents[m].get("attrs") or {}).get("namespace"))
        label = nss.most_common(1)[0][0] if nss else ents[gods[0]]["name"]
        out.append({"key": "c:" + gods[0][:110], "label": str(label)[:120], "size": len(members), "god_nodes": gods})
    return out


def finalize(merged: dict[str, Any], *, files: dict[str, str], prefix: str, snap: str, mode: str,
             changes: list[dict[str, str]], with_communities: bool = True) -> dict[str, Any]:
    ents: dict[str, dict] = merged["entities"]
    edges: list[dict] = [e for e in merged["edges"] if e["src"] in ents and e["dst"] in ents and e["src"] != e["dst"]]
    for e in ents.values():
        rel = e["path"][len(prefix):] if e["path"].startswith(prefix) else ""
        e["hash"] = _h(e["kind"], e["name"], e.get("signature", ""), json.dumps(e.get("attrs") or {}, sort_keys=True),
                       files.get(rel, ""))
        if e.get("line") is None:
            e.pop("line", None)
    comms = communities(ents, edges) if with_communities else []
    if mode == "incremental":
        touched = {c["path"] for c in changes}
        keep = {k for k, e in ents.items() if e["path"] in touched}
        edges = [e for e in edges if e["src"] in keep or e["dst"] in keep]
        needed = keep | {e["src"] for e in edges} | {e["dst"] for e in edges}
        ents = {k: v for k, v in ents.items() if k in needed}
        comms = []
    return {"format": PAYLOAD_FORMAT, "mode": mode, "snapshot_id": snap,
            "indexer": {"name": "code_indexer", "version": __version__, "graphify": GRAPHIFY_PIN},
            "entities": sorted(ents.values(), key=lambda e: e["key"]),
            "edges": sorted(edges, key=lambda e: (e["src"], e["dst"], e["kind"])),
            "communities": comms, "file_changes": changes}
