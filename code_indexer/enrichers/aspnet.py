"""ASP.NET MVC 5 / Web API / Core: controllers, endpoints (routes, verbs, auth, filters), DI, EF code-first and
which classes use which EF context. Parsed with tree-sitter C#; only names, kinds and line numbers are emitted."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import tree_sitter_c_sharp as tscs
from tree_sitter import Language, Node, Parser

_PARSER = Parser(Language(tscs.language()))
HTTP = {"HttpGet": "GET", "HttpPost": "POST", "HttpPut": "PUT", "HttpDelete": "DELETE", "HttpPatch": "PATCH",
        "HttpHead": "HEAD", "HttpOptions": "OPTIONS"}
CTRL_BASES = {"Controller", "ApiController", "ControllerBase", "AsyncController"}
# attributes that are routing/binding/doc noise rather than behaviour filters
NOT_FILTERS = {"Route", "RoutePrefix", "ActionName", "NonAction", "AllowAnonymous", "Authorize", "ApiController",
               "Area", "RouteArea", "Produces", "ProducesResponseType", "Consumes", "FromBody", "FromQuery",
               "FromRoute", "FromForm", "FromServices", "Obsolete", "Description", "SwaggerOperation",
               "ApiExplorerSettings", "ResponseType", "AcceptVerbs", "ChildActionOnly", "ValidateAntiForgeryToken",
               *HTTP}
ACTION_RET = re.compile(r"^(async\s+)?(Task<)?\s*(I?ActionResult|ActionResult<.*>|IActionResult|JsonResult|ViewResult|"
                        r"PartialViewResult|ContentResult|FileResult|FileContentResult|FileStreamResult|RedirectResult|"
                        r"RedirectToRouteResult|HttpResponseMessage|IHttpActionResult|EmptyResult|JavaScriptResult)\b")
CTX_DECL = re.compile(r"\bclass\s+(\w+)[^{;]*?:\s*[^{;]*?\b(?:\w*DbContext|ObjectContext)\b")
DI_TYPE = re.compile(r"^I[A-Z]\w+$")
DI_SUFFIX = ("Service", "Repository", "Context", "Entities", "Options", "Logger", "Manager", "Provider", "Client")


def _t(n: Node | None) -> str:
    return n.text.decode("utf-8", "replace") if n is not None and n.text is not None else ""


def _simple(type_text: str) -> str:
    return re.sub(r"<.*", "", type_text).strip().rstrip("?").split(".")[-1]


def attrs_of(node: Node) -> list[tuple[str, str]]:
    out = []
    for ch in node.children:
        if ch.type == "attribute_list":
            for a in ch.children:
                if a.type == "attribute":
                    name = _t(a.child_by_field_name("name")).split(".")[-1]
                    name = name[:-9] if name.endswith("Attribute") and len(name) > 9 else name
                    args = next((_t(c) for c in a.children if c.type == "attribute_argument_list"), "")
                    out.append((name, args))
    return out


def _first_str(args: str) -> str | None:
    m = re.search(r'"([^"]*)"', args or "")
    return m.group(1) if m else None


def _bases(cls: Node) -> list[str]:
    bl = cls.child_by_field_name("bases") or next((c for c in cls.children if c.type == "base_list"), None)
    if bl is None:
        return []
    return [_simple(_t(c)) for c in bl.children if c.type not in (",", ":")]


def _mods(n: Node) -> set[str]:
    return {_t(c) for c in n.children if c.type == "modifier"}


def _walk(n: Node, types: tuple[str, ...]):  # type: ignore[no-untyped-def]
    stack = [n]
    while stack:
        cur = stack.pop()
        if cur.type in types:
            yield cur
        stack.extend(reversed(cur.children))


def context_names(root: Path, files: list[str]) -> set[str]:
    names: set[str] = set()
    for rel in files:
        try:
            names.update(CTX_DECL.findall((root / rel).read_text("utf-8", "replace")))
        except OSError:
            continue
    return names


def enrich_file(src: bytes, rel: str, out: dict[str, list[Any]], contexts: set[str]) -> None:
    tree = _PARSER.parse(src)

    def visit(node: Node, ns: str, area: str | None) -> None:
        if node.type in ("namespace_declaration", "file_scoped_namespace_declaration"):
            ns = _t(node.child_by_field_name("name"))
            m = re.search(r"\.Areas\.(\w+)\.", ns + ".")
            area = m.group(1) if m else area
        if node.type in ("class_declaration", "record_declaration"):
            handle_class(node, ns, area)
        for ch in node.children:
            visit(ch, ns, area)

    def handle_class(cls: Node, ns: str, area: str | None) -> None:
        cname = _t(cls.child_by_field_name("name"))
        qn = f"{ns}.{cname}" if ns else cname
        line = cls.start_point[0] + 1
        bases = _bases(cls)
        cattrs = attrs_of(cls)
        body = cls.child_by_field_name("body")
        members = list(body.children) if body is not None else []
        if cname in contexts or any(b.endswith("DbContext") or b == "ObjectContext" for b in bases):
            out["entities"].append({"kind": "db_context", "qn": qn, "name": cname, "path": rel, "line": line})
            for m in members:
                if m.type == "property_declaration":
                    mm = re.match(r"(?:virtual\s+)?I?DbSet<\s*([\w.]+)\s*>", _t(m.child_by_field_name("type")))
                    if mm:
                        out["edges"].append({"kind": "maps_to", "src": qn, "dst": mm.group(1).split(".")[-1],
                                             "via": "DbSet", "path": rel, "line": m.start_point[0] + 1})
        for name, args in cattrs:
            if name == "Table" and _first_str(args):
                out["edges"].append({"kind": "maps_to", "src": qn, "dst": "table:" + (_first_str(args) or ""),
                                     "via": "[Table]", "path": rel, "line": line})
        for mm in re.finditer(r"Entity<\s*([\w.]+)\s*>\(\)\s*\.ToTable\(\s*\"([^\"]+)\"", _t(cls)):
            out["edges"].append({"kind": "maps_to", "src": mm.group(1).split(".")[-1], "dst": "table:" + mm.group(2),
                                 "via": "ToTable", "path": rel})
        # DI (constructor parameters) and EF context use (new X(), fields, properties, parameters)
        uses: dict[str, str] = {}
        for m in members:
            if m.type == "constructor_declaration":
                pl = m.child_by_field_name("parameters")
                for p in (pl.children if pl is not None else []):
                    if p.type == "parameter":
                        ty = _simple(_t(p.child_by_field_name("type")))
                        if ty in contexts:
                            uses.setdefault(ty, "ctor")
                        if ty and (DI_TYPE.match(ty) or ty.endswith(DI_SUFFIX)):
                            out["edges"].append({"kind": "injects", "src": qn, "dst": ty, "path": rel,
                                                 "line": m.start_point[0] + 1})
            elif m.type in ("field_declaration", "property_declaration"):
                tn = m.child_by_field_name("type")
                if tn is None:
                    vd = next((c for c in m.children if c.type == "variable_declaration"), None)
                    tn = vd.child_by_field_name("type") if vd is not None else None
                ty = _simple(_t(tn))
                if ty in contexts:
                    uses.setdefault(ty, "member")
        for oc in _walk(cls, ("object_creation_expression",)):
            ty = _simple(_t(oc.child_by_field_name("type")))
            if ty in contexts:
                uses.setdefault(ty, "new")
        for ty, via in uses.items():
            if ty != cname:
                out["uses"].append({"src": qn, "dst": ty, "via": via, "path": rel})
        # Routes
        is_ctrl = cname.endswith("Controller") and any(b in CTRL_BASES or b.endswith("Controller") for b in bases)
        if not is_ctrl:
            return
        is_api = any(b in ("ApiController", "ControllerBase") for b in bases) or any(n == "ApiController" for n, _ in cattrs)
        prefix = next((_first_str(a) for n, a in cattrs if n in ("Route", "RoutePrefix") and _first_str(a) is not None), None)
        c_auth = any(n == "Authorize" or n.endswith("Authorize") for n, _ in cattrs)
        c_anon = any(n == "AllowAnonymous" for n, _ in cattrs)
        c_filters = [n for n, _ in cattrs if n not in NOT_FILTERS]
        ctrl = cname[:-10]
        out["entities"].append({"kind": "controller", "qn": qn, "name": cname, "path": rel, "line": line,
                                "api": is_api, "area": area or "", "filters": c_filters})
        for m in members:
            if m.type != "method_declaration":
                continue
            mods = _mods(m)
            if "public" not in mods or "static" in mods:
                continue
            mattrs = attrs_of(m)
            if any(n == "NonAction" for n, _ in mattrs):
                continue
            ret = _t(m.child_by_field_name("returns") or m.child_by_field_name("type"))
            verbs = sorted({HTTP[n] for n, _ in mattrs if n in HTTP})
            if not verbs and not ACTION_RET.match(ret) and not is_api:
                continue
            aname = _t(m.child_by_field_name("name"))
            action = next((_first_str(a) for n, a in mattrs if n == "ActionName" and _first_str(a)), None) or aname
            tmpl = next((_first_str(a) for n, a in mattrs if (n == "Route" or n in HTTP) and _first_str(a) is not None), None)
            if tmpl is not None:
                route = tmpl if tmpl.startswith("~/") or prefix is None else f"{prefix}/{tmpl}".strip("/")
                source = "attribute"
            elif prefix is not None:
                route, source = prefix.replace("[controller]", ctrl).replace("[action]", action), "attribute"
            else:
                route, source = "/".join(x for x in (area, ctrl, action) if x), "convention"
            route = route.replace("[controller]", ctrl).replace("[action]", action)
            auth = (c_auth or any(n == "Authorize" or n.endswith("Authorize") for n, _ in mattrs)) and not (
                c_anon or any(n == "AllowAnonymous" for n, _ in mattrs))
            filters = sorted(set(c_filters) | {n for n, _ in mattrs if n not in NOT_FILTERS})
            out["endpoints"].append({"controller": qn, "action": aname, "verbs": verbs or ["ANY"], "route": route,
                                     "route_source": source, "authorize": auth, "filters": filters, "path": rel,
                                     "line": m.start_point[0] + 1})

    visit(tree.root_node, "", None)


def register_calls(text: str, rel: str, out: dict[str, list[Any]]) -> None:
    for m in re.finditer(r"Add(Scoped|Transient|Singleton)<\s*([\w.]+)\s*(?:,\s*([\w.]+))?\s*>", text):
        out["edges"].append({"kind": "binds", "src": m.group(2).split(".")[-1], "dst": (m.group(3) or m.group(2)).split(".")[-1],
                             "lifetime": m.group(1).lower(), "path": rel, "line": text[:m.start()].count("\n") + 1})
    for m in re.finditer(r"RegisterType<\s*([\w.]+)\s*,\s*([\w.]+)\s*>", text):
        out["edges"].append({"kind": "binds", "src": m.group(1).split(".")[-1], "dst": m.group(2).split(".")[-1],
                             "lifetime": "unity", "path": rel, "line": text[:m.start()].count("\n") + 1})


def run(root: Path, files: list[str], out: dict[str, list[Any]]) -> None:
    contexts = context_names(root, files)
    for rel in files:
        try:
            src = (root / rel).read_bytes()
            enrich_file(src, rel, out, contexts)
            register_calls(src.decode("utf-8", "replace"), rel, out)
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the index
            out["errors"].append(f"{rel}: {type(exc).__name__}")
