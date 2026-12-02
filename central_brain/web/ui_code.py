"""Phase 12.1-12.4: code-graph REST (ingest, read API, memory links) and the Code pages."""

from __future__ import annotations

import json
import zlib
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.models import ForbiddenError, ValidationError
from central_brain.web.ui import _base, _esc, _require_user

MAX_BODY = 64 * 1024 * 1024
MAX_GZIP_BODY = 16 * 1024 * 1024


def _gunzip_capped(body: bytes, limit: int) -> bytes | None:
    """Inflate a gzip body, refusing (None) if the result would exceed ``limit`` (zip-bomb safe)."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(body, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        return None
    return out


def create_code_routes(db: Database) -> list[Route]:
    async def api_code_ingest(request: Request) -> Response:
        user = _require_user(request)
        space = request.path_params["space"]
        source = request.query_params.get("source", "")
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"error": "Payload too large (max 64 MB)"}, status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY:
            return JSONResponse({"error": "Payload too large (max 64 MB)"}, status_code=413)
        if request.headers.get("content-encoding", "").lower() == "gzip":
            if len(body) > MAX_GZIP_BODY:
                return JSONResponse({"error": "Payload too large (max 16 MB compressed)"}, status_code=413)
            try:
                inflated = _gunzip_capped(body, MAX_BODY)
            except zlib.error:
                return JSONResponse({"error": "Body is not valid gzip"}, status_code=400)
            if inflated is None:
                return JSONResponse({"error": "Payload too large (max 64 MB)"}, status_code=413)
            body = inflated
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return JSONResponse({"error": "Body must be JSON"}, status_code=400)
        try:
            res = await run_in_threadpool(db.code_ingest, space, source, payload, actor=user, trigger="api",
                                          root_label=request.query_params.get("root_label", ""))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc).strip("'\"")}, status_code=404)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(res, status_code=201)

    async def api_code_status(request: Request) -> Response:
        user = _require_user(request)
        try:
            return JSONResponse(await run_in_threadpool(db.code_source_status, request.path_params["space"], user=user))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    def _q(request: Request, name: str, default: str = "") -> str:
        return request.query_params.get(name, default)

    def _int(request: Request, name: str, default: int) -> int:
        try:
            return int(request.query_params.get(name, default))
        except ValueError:
            return default

    def _kinds(request: Request, name: str = "kinds") -> list[str] | None:
        return [k.strip() for k in _q(request, name).split(",") if k.strip()] or None

    async def _call(fn, *a, **kw) -> Response:  # type: ignore[no-untyped-def]
        try:
            return JSONResponse(await run_in_threadpool(fn, *a, **kw))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except KeyError as exc:
            return JSONResponse({"error": str(exc).strip("'\"")}, status_code=404)

    async def api_code_search(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_search, _q(request, "q"), user=user, space=None, kinds=_kinds(request),
                           limit=_int(request, "limit", 20))

    async def api_code_space_search(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_search, _q(request, "q"), user=user, space=request.path_params["space"],
                           kinds=_kinds(request), limit=_int(request, "limit", 20))

    async def api_code_entity(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_entity_get, request.path_params["ref"], user=user, limit=_int(request, "limit", 30))

    async def api_code_neighbors(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_graph_query, request.path_params["ref"], user=user,
                           direction=_q(request, "direction", "both"), edge_kinds=_kinds(request, "edge_kinds"),
                           depth=_int(request, "depth", 1), limit=_int(request, "limit", 100))

    async def api_code_impact(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_impact, request.path_params["ref"], user=user, depth=_int(request, "depth", 3),
                           limit=_int(request, "limit", 200))

    async def api_code_changes(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_changes, request.path_params["space"], user=user, source=_q(request, "source") or None,
                           runs=_int(request, "runs", 5))

    async def api_code_communities(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_communities, request.path_params["space"], user=user,
                           source=_q(request, "source") or None, limit=_int(request, "limit", 30))

    async def api_code_god_nodes(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_god_nodes, request.path_params["space"], user=user, kinds=_kinds(request),
                           limit=_int(request, "limit", 20))

    async def api_code_endpoints(request: Request) -> Response:
        user = _require_user(request)
        auth = {"yes": True, "true": True, "no": False, "false": False}.get(_q(request, "authorize").lower())
        return await _call(db.code_endpoints, request.path_params["space"], user=user, query=_q(request, "q"),
                           authorize=auth, filter_name=_q(request, "filter"), verb=_q(request, "verb"),
                           limit=_int(request, "limit", 50), offset=_int(request, "offset", 0))

    async def api_code_stale_links(request: Request) -> Response:
        user = _require_user(request)
        return await _call(db.code_stale_links, request.path_params["space"], user=user, limit=_int(request, "limit", 100))

    def _mid(request: Request) -> int:
        try:
            return int(request.path_params["memory_id"])
        except ValueError:
            raise ValidationError("memory id must be a number") from None

    async def api_memory_code_links(request: Request) -> Response:
        user = _require_user(request)
        try:
            mid = _mid(request)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await _call(db.memory_code_links, mid, user=user)

    async def api_memory_code_suggest(request: Request) -> Response:
        user = _require_user(request)
        try:
            mid = _mid(request)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await _call(db.code_link_suggest, mid, user=user, limit=_int(request, "limit", 10))

    async def api_memory_code_link(request: Request) -> Response:
        user = _require_user(request)
        try:
            mid = _mid(request)
            data = await request.json()
        except (ValidationError, ValueError):
            return JSONResponse({"error": "Body must be JSON {\"entity\": \"C-123\", \"relation\": \"mentions\"}"},
                                status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "Body must be a JSON object"}, status_code=400)
        resp = await _call(db.memory_code_link, mid, data.get("entity"), actor=user,
                           relation=str(data.get("relation") or "mentions"))
        if resp.status_code == 200:
            resp.status_code = 201
        return resp

    async def api_memory_code_unlink(request: Request) -> Response:
        user = _require_user(request)
        try:
            mid = _mid(request)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await _call(db.memory_code_unlink, mid, request.path_params["ref"], actor=user,
                           relation=_q(request, "relation"))

    # --- pages -------------------------------------------------------------
    def _page(title: str, body: str, user, status: int = 200, extra: str = "") -> HTMLResponse:  # type: ignore[no-untyped-def]
        return HTMLResponse(_base(title, body + extra, user=user), status_code=status)

    def _ent_link(x: dict) -> str:
        loc = f' <span class="text-muted small">{_esc(x["path"] or "")}{":" + str(x["line"]) if x.get("line") else ""}</span>'
        return (f'<a href="/code/entity/{x["ref"]}">{_esc(x["name"])}</a> <span class="badge bg-light text-dark">'
                f'{_esc(x["kind"])}</span>{loc if x.get("path") else ""}')

    def _search_form(action: str, q: str) -> str:
        return (f'<form class="mb-3" method="get" action="{action}"><div class="input-group">'
                f'<input class="form-control" name="q" value="{_esc(q)}" maxlength="200" '
                'placeholder="Class, controller, route, table, config key..."><button class="btn btn-primary">Search code</button>'
                '</div></form>')


    def _graph_assets() -> str:
        return (
            '<link rel="stylesheet" href="/static/css/code-graph.css">'
            '<script src="/static/js/vendor/vis-network.min.js"></script>'
            '<script src="/static/js/code-graph.js"></script>'
        )

    def _graph_block(payload: dict, title: str) -> str:
        data = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).replace("<", r"\u003c")
        return (
            f'<div class="card shadow mb-3"><div class="card-body p-0">'
            f'<h3 class="h6 px-3 pt-3 mb-0">{_esc(title)}</h3>'
            f'<div id="code-graph" class="code-graph" role="img" aria-label="{_esc(title)}"></div>'
            f'<script type="application/json" id="code-graph-data">{data}</script>'
            f"</div></div>"
            f"{_graph_assets()}"
        )

    def _vis_from_neighborhood(payload: dict, path_refs: set[str] | None = None) -> dict:
        marked = path_refs or set()
        raw_nodes = list(payload.get("nodes") or [])
        root = payload.get("root") or payload.get("entity")
        if root and root["ref"] not in {n["ref"] for n in raw_nodes}:
            raw_nodes = [root, *raw_nodes]
        nodes = []
        for n in raw_nodes:
            cite = f"{n['path']}:{n['line']}" if n.get("path") and n.get("line") else (n.get("path") or "")
            title = f"{n.get('kind') or 'entity'} {n.get('qualified_name') or n.get('name') or n['ref']}"
            if cite:
                title += f" ({cite})"
            nodes.append({
                "id": n["ref"],
                "label": n.get("name") or n["ref"],
                "kind": n.get("kind") or "entity",
                "title": title,
                "url": f"/code/entity/{n['ref']}",
                "path": n["ref"] in marked,
            })
        edges = []
        for e in payload.get("edges") or []:
            src = e.get("src") or e.get("from")
            dst = e.get("dst") or e.get("to")
            kind = e.get("kind") or ""
            edges.append({
                "from": src,
                "to": dst,
                "kind": kind,
                "label": kind,
                "path": bool(e.get("path")) or (src in marked and dst in marked),
                "arrows": "to",
            })
        return {"nodes": nodes, "edges": edges}

    def _path_form(space: str, start: str = "", end: str = "", max_hops: str = "6") -> str:
        action = f"/code/{quote(space)}/path"
        return (
            f'<form class="row g-2 align-items-end mb-3 code-graph-form" method="get" action="{action}">'
            f'<div class="col-md-4"><label class="form-label mb-0">From</label>'
            f'<input class="form-control form-control-sm" name="from" value="{_esc(start)}" required '
            f'placeholder="name, qualified name, or C-id"></div>'
            f'<div class="col-md-4"><label class="form-label mb-0">To</label>'
            f'<input class="form-control form-control-sm" name="to" value="{_esc(end)}" required '
            f'placeholder="name, qualified name, or C-id"></div>'
            f'<div class="col-md-2"><label class="form-label mb-0">Max hops</label>'
            f'<input class="form-control form-control-sm code-graph-hops" name="max_hops" '
            f'type="number" min="0" max="12" value="{_esc(max_hops)}"></div>'
            f'<div class="col-md-2"><button class="btn btn-sm btn-primary w-100" type="submit">Find path</button></div>'
            f"</form>"
        )

    def _candidate_list(space: str, side: str, result: dict, other: str) -> str:
        cands = result.get("candidates") or []
        if result.get("entity") or not cands:
            return ""
        bits = [f'<p class="mb-1">Multiple matches for <code>{_esc(result.get("query") or side)}</code>. Pick one:</p><ul>']
        for c in cands:
            if side == "from":
                href = f"/code/{quote(space)}/path?from={quote(c['ref'])}&to={quote(other)}"
            else:
                href = f"/code/{quote(space)}/path?from={quote(other)}&to={quote(c['ref'])}"
            qn = c.get("qualified_name") or ""
            bits.append(
                f'<li><a href="{href}">{_esc(c.get("name") or c["ref"])}</a> '
                f'<span class="text-muted">{_esc(c.get("kind") or "")} {_esc(qn)} {c["ref"]}</span></li>'
            )
        bits.append("</ul>")
        return "".join(bits)

    def _results(res: dict) -> str:
        rows = "".join(f'<li>{_ent_link(x)} <span class="small text-muted">· {_esc(x["space"])} · {x["ref"]}</span></li>'
                       for x in res["results"])
        return f'<ul class="mb-3">{rows}</ul>' if rows else '<p class="text-muted">No matches.</p>'

    async def code_home(request: Request) -> Response:
        user = _require_user(request)
        q = _q(request, "q")
        spaces = await run_in_threadpool(db._code_spaces, user, None)
        cards = ""
        for sp in spaces:
            st = await run_in_threadpool(db.code_source_status, sp, user=user)
            srcs = ", ".join(f'{_esc(s["name"])} ({s["entity_total"]:,} entities, {s["edges"]:,} edges)' for s in st["sources"])
            cards += f'<li><a href="/code/{quote(sp)}">{_esc(sp)}</a>: {srcs}</li>'
        res_html = ""
        if q.strip():
            try:
                res_html = _results(await run_in_threadpool(db.code_search, q, user=user))
            except ValidationError as exc:
                res_html = f'<div class="alert alert-warning">{_esc(exc)}</div>'
        body = (_search_form("/code", q) + res_html + '<div class="card shadow"><div class="card-body"><h3 class="h6">'
                'Spaces with code</h3>' + (f"<ul>{cards}</ul>" if cards else '<p class="text-muted mb-0">No code indexed in '
                'spaces you can see. See docs/code-graph.md.</p>') + '<p class="small text-muted mb-0">Structure only: names, '
                'kinds, paths and lines. No code bodies or config values are stored.</p></div></div>')
        return _page("Code", body, user)

    async def code_space_page(request: Request) -> Response:
        user = _require_user(request)
        space = request.path_params["space"]
        q, eq = _q(request, "q"), _q(request, "eq")
        auth = {"yes": True, "no": False}.get(_q(request, "authorize"))
        filt, offset = _q(request, "filter"), max(0, _int(request, "offset", 0))
        try:
            st = await run_in_threadpool(db.code_source_status, space, user=user)
            eps = await run_in_threadpool(db.code_endpoints, space, user=user, query=eq, authorize=auth, filter_name=filt,
                                          limit=50, offset=offset)
            stale = await run_in_threadpool(db.code_stale_links, space, user=user, limit=50)
            gods = await run_in_threadpool(db.code_god_nodes, space, user=user, limit=10)
            ch = await run_in_threadpool(db.code_changes, space, user=user, runs=3, limit=10)
            res_html = _results(await run_in_threadpool(db.code_search, q, user=user, space=space)) if q.strip() else ""
        except ForbiddenError as exc:
            return _page("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user, 403)
        except ValidationError as exc:
            return _page("Code", f'<div class="alert alert-warning">{_esc(exc)}</div>', user, 400)
        src_rows = "".join(
            f'<tr><td>{_esc(s["name"])}</td><td>{s["entity_total"]:,}</td><td>{s["edges"]:,}</td><td>{s["stale_refs"]}</td>'
            f'<td class="small">{_esc(", ".join(f"{k} {v:,}" for k, v in list(s["entities"].items())[:8]))}</td>'
            f'<td class="small">{_esc(s["last_run_at"] or "")}</td></tr>' for s in st["sources"])
        ep_rows = "".join(
            f'<tr><td><a href="/code/entity/{x["ref"]}">{_esc(" ".join(x["attrs"].get("verbs", [])))}</a></td>'
            f'<td>{_esc(x["attrs"].get("route", ""))}</td><td>{"yes" if x["attrs"].get("authorize") else "no"}</td>'
            f'<td class="small">{_esc(", ".join(x["attrs"].get("filters", [])))}</td>'
            f'<td class="small text-muted">{_esc(x["path"] or "")}:{x["line"] or ""}</td></tr>' for x in eps["endpoints"])
        nav = ""
        base = f"/code/{quote(space)}?eq={quote(eq)}&authorize={quote(_q(request, 'authorize'))}&filter={quote(filt)}"
        if offset > 0:
            nav += f'<a class="me-3" href="{base}&offset={max(0, offset - 50)}">&laquo; previous</a>'
        if offset + 50 < eps["total"]:
            nav += f'<a href="{base}&offset={offset + 50}">next &raquo;</a>'
        stale_rows = "".join(
            f'<li><a href="/memories/{i["memory_id"]}">#{i["memory_id"]}</a> {_esc(i["lead"])} → {_ent_link(i["entity"])} '
            f'<span class="badge bg-warning text-dark">{_esc(i["reason"] or "stale")}</span></li>' for i in stale["items"])
        god_rows = "".join(f'<li>{_ent_link(n)} <span class="small text-muted">degree {n["degree"]}</span></li>'
                           for n in gods["nodes"])
        run_rows = "".join(
            f'<li class="small">run {r["run_id"]} · {_esc(r["source"])} · {_esc(r["mode"])} · {_esc(r["status"])} · '
            f'{_esc(", ".join(f"{k} {v}" for k, v in r["changes"].items()))} · {_esc(r["finished_at"] or "")}</li>'
            for r in ch["runs"])
        sel = _q(request, "authorize")
        body = (
            _search_form(f"/code/{quote(space)}", q) + res_html
            + f'<p><a href="/code/{quote(space)}/path">Find a path between two entities</a></p>'
            + _path_form(space)
            + '<div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Sources</h3><table class="table table-sm">'
            '<thead><tr><th>Source</th><th>Entities</th><th>Edges</th><th>Stale links</th><th>Kinds</th><th>Last run</th></tr>'
            f'</thead><tbody>{src_rows or "<tr><td colspan=6>No code indexed in this space.</td></tr>"}</tbody></table>'
            f'<ul class="mb-0">{run_rows}</ul></div></div>'
            + f'<div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Endpoints ({eps["total"]:,})</h3>'
            f'<form class="row g-2 mb-2" method="get" action="/code/{quote(space)}">'
            f'<div class="col-md-5"><input class="form-control form-control-sm" name="eq" value="{_esc(eq)}" placeholder="route or path"></div>'
            '<div class="col-md-2"><select class="form-select form-select-sm" name="authorize">'
            f'<option value="">auth: any</option><option value="yes"{" selected" if sel == "yes" else ""}>[Authorize]</option>'
            f'<option value="no"{" selected" if sel == "no" else ""}>anonymous</option></select></div>'
            f'<div class="col-md-3"><input class="form-control form-control-sm" name="filter" value="{_esc(filt)}" placeholder="filter, e.g. SuperAccess"></div>'
            '<div class="col-md-2"><button class="btn btn-sm btn-secondary w-100">Filter</button></div></form>'
            '<table class="table table-sm"><thead><tr><th>Verbs</th><th>Route</th><th>Auth</th><th>Filters</th><th>Where</th></tr></thead>'
            f'<tbody>{ep_rows or "<tr><td colspan=5>None.</td></tr>"}</tbody></table>{nav}</div></div>'
            + f'<div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Needs review: memories whose code changed '
            f'({stale["total"]})</h3>' + (f"<ul>{stale_rows}</ul>" if stale_rows else '<p class="text-muted mb-0">None.</p>')
            + '</div></div>'
            + f'<div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Most connected</h3><ul class="mb-0">{god_rows}</ul></div></div>')
        return _page(f"Code · {space}", body, user)

    async def code_entity_page(request: Request) -> Response:
        user = _require_user(request)
        ref = request.path_params["ref"]
        try:
            e = await run_in_threadpool(db.code_entity_get, ref, user=user, limit=25)
            imp = await run_in_threadpool(db.code_impact, ref, user=user, depth=3, limit=200)
            mems = await run_in_threadpool(db.code_entity_memories, ref, user=user)
            depth = 2 if _int(request, "depth", 1) >= 2 else 1
            neighborhood = await run_in_threadpool(
                db.code_graph_query, ref, user=user, depth=depth, limit=80,
            )
        except ValidationError as exc:
            return _page("Code", f'<div class="alert alert-warning">{_esc(exc)}</div>', user, 400)
        except KeyError:
            return _page("Not found", '<div class="alert alert-warning">Code entity not found.</div>', user, 404)
        ent = e["entity"]
        attrs = ent.get("attrs") or {}
        facts = "".join(f'<li><strong>{_esc(k)}</strong>: {_esc(", ".join(map(str, v)) if isinstance(v, list) else v)}</li>'
                        for k, v in attrs.items())

        def edges_html(groups: dict, arrow: str) -> str:
            out = ""
            for kind, g in groups.items():
                items = "".join(f"<li>{_ent_link(x)}"
                                + (f' <span class="small text-muted">({_esc(x["confidence"])})</span>' if x["confidence"] != "EXTRACTED" else "")
                                + "</li>" for x in g["items"])
                more = f'<li class="text-muted small">… {g["count"] - len(g["items"])} more</li>' if g["count"] > len(g["items"]) else ""
                out += f'<h4 class="h6 mt-2">{arrow} {_esc(kind)} ({g["count"]})</h4><ul class="small">{items}{more}</ul>'
            return out or '<p class="text-muted small">None.</p>'

        imp_eps = "".join(f"<li>{_ent_link(x)}</li>" for x in imp["affected"].get("api_endpoint", [])[:30])
        imp_sum = ", ".join(f"{_esc(k)} {v}" for k, v in imp["summary"].items()) or "nothing found"
        mem_rows = "".join(
            f'<li><a href="/memories/{m["memory_id"]}">#{m["memory_id"]}</a> {_esc(m["lead"])} '
            f'<span class="badge bg-light text-dark">{_esc(m["relation"])}</span>'
            + (f' <span class="badge bg-warning text-dark">stale: {_esc(m["stale_reason"])}</span>' if m["stale"] else "")
            + "</li>" for m in mems)
        msg = _q(request, "message") or _q(request, "error")
        body = (
            (f'<div class="alert alert-info">{_esc(msg)}</div>' if msg else "")
            + f'<div class="card shadow mb-3"><div class="card-body"><h2 class="h5">{_esc(ent["name"])} '
            f'<span class="badge bg-secondary">{_esc(ent["kind"])}</span> <span class="small text-muted">{ent["ref"]}</span></h2>'
            f'<p class="small mb-1">{_esc(ent["space"])} · {_esc(ent["source"])} · {_esc(ent["path"] or "")}'
            f'{":" + str(ent["line"]) if ent.get("line") else ""}</p>'
            + (f'<p class="small mb-1"><code>{_esc(ent["signature"])}</code></p>' if ent.get("signature") else "")
            + (f'<ul class="small mb-0">{facts}</ul>' if facts else "") + '</div></div>'
            + _path_form(ent["space"], start=ent["ref"])
            + f'<p class="small"><a href="/code/entity/{ent["ref"]}?depth={2 if depth == 1 else 1}">'
            f'Neighborhood: {depth} hop{"" if depth == 1 else "s"} '
            f'(switch to {2 if depth == 1 else 1})</a></p>'
            + _graph_block(_vis_from_neighborhood(neighborhood, path_refs={ent["ref"]}),
                           "Neighborhood (cap 80)")
            + ('<p class="small text-muted">Graph was capped at 80 nodes.</p>'
               if neighborhood.get("truncated") else "")
            + '<div class="row"><div class="col-md-6"><div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Outgoing</h3>'
            + edges_html(e["out"], "→") + '</div></div></div><div class="col-md-6"><div class="card shadow mb-3"><div class="card-body">'
            '<h3 class="h6">Incoming</h3>' + edges_html(e["in"], "←") + '</div></div></div></div>'
            + f'<div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Impact (what depends on this)</h3><p class="small">{imp_sum}</p>'
            + (f'<ul class="small">{imp_eps}</ul>' if imp_eps else "") + '</div></div>'
            + '<div class="card shadow mb-3"><div class="card-body"><h3 class="h6">Linked memories</h3>'
            + (f"<ul>{mem_rows}</ul>" if mem_rows else '<p class="text-muted small">None yet.</p>')
            + f'<form class="row g-2" method="post" action="/code/entity/{ent["ref"]}/link">'
            '<div class="col-md-3"><input class="form-control form-control-sm" name="memory_id" placeholder="memory id" required></div>'
            '<div class="col-md-3"><select class="form-select form-select-sm" name="relation"><option>mentions</option>'
            '<option>implements</option><option>verified_by</option></select></div>'
            '<div class="col-md-3"><button class="btn btn-sm btn-primary">Link memory</button></div></form>'
            '<p class="small text-muted mt-2 mb-0">Linking needs write access to the memory\'s space. Linking again re-verifies a stale link.</p>'
            '</div></div>')
        return _page(f"Code · {ent['name']}", body, user)


    async def api_code_path(request: Request) -> Response:
        user = _require_user(request)
        space = (_q(request, "project") or _q(request, "space")).strip()
        return await _call(
            db.code_path, _q(request, "from") or _q(request, "start"),
            _q(request, "to") or _q(request, "end"),
            user=user, space=space, max_hops=_int(request, "max_hops", 6),
        )

    async def api_code_space_path(request: Request) -> Response:
        user = _require_user(request)
        return await _call(
            db.code_path, _q(request, "from") or _q(request, "start"),
            _q(request, "to") or _q(request, "end"),
            user=user, space=request.path_params["space"],
            max_hops=_int(request, "max_hops", 6),
        )

    async def code_path_page(request: Request) -> Response:
        user = _require_user(request)
        space = request.path_params["space"]
        start, end = _q(request, "from"), _q(request, "to")
        hops_val = _q(request, "max_hops") or "6"
        bits = [
            f'<p class="text-muted small mb-1"><a href="/code">Code</a> / '
            f'<a href="/code/{quote(space)}">{_esc(space)}</a> / Path</p>',
            '<h1 class="h4">Path</h1>',
            _path_form(space, start, end, hops_val),
        ]
        extra = _graph_assets()
        if start and end:
            try:
                res = await run_in_threadpool(
                    db.code_path, start, end, user=user, space=space, max_hops=int(hops_val or 6),
                )
            except ForbiddenError as exc:
                return _page("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user, 403, extra)
            except ValidationError as exc:
                bits.append(f'<div class="alert alert-warning">{_esc(exc)}</div>')
                return _page("Path", "\n".join(bits), user, extra=extra)
            if res.get("found"):
                hops = res["hops"]
                bits.append(
                    f'<p class="mb-1">{hops} hop{"" if hops == 1 else "s"} in {res.get("ms", 0)} ms</p>'
                )
                bits.append(f'<pre class="code-graph-path-text p-3">{_esc(res.get("text") or "")}</pre>')
                if res.get("citations"):
                    bits.append(
                        "<p class='small text-muted'>Citations: "
                        + ", ".join(_esc(c) for c in res["citations"])
                        + "</p>"
                    )
                bits.append("<ol>")
                for n in res.get("nodes") or []:
                    bits.append(f"<li>{_ent_link(n)}</li>")
                bits.append("</ol>")
                bits.append(_graph_block(res.get("graph") or {"nodes": [], "edges": []}, "Path"))
                extra = ""
            elif res.get("ambiguous"):
                bits.append("<p>The names were ambiguous. Choose a candidate and search again.</p>")
                bits.append(_candidate_list(space, "from", res.get("from") or {}, end))
                bits.append(_candidate_list(space, "to", res.get("to") or {}, start))
            elif res.get("reason"):
                bits.append(f'<p>{_esc(res["reason"])}.</p>')
            else:
                missing = []
                if not (res.get("from") or {}).get("entity"):
                    missing.append(start)
                if not (res.get("to") or {}).get("entity"):
                    missing.append(end)
                bits.append("<p>Could not resolve " + ", ".join(_esc(m) for m in missing) + " in this space.</p>")
        try:
            # Probe access even when the form is empty so a forbidden space 403s.
            await run_in_threadpool(db._code_spaces, user, space)
        except ForbiddenError as exc:
            return _page("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user, 403, extra)
        return _page("Path", "\n".join(bits), user, extra=extra)

    async def code_entity_link_form(request: Request) -> Response:
        user = _require_user(request)
        ref = request.path_params["ref"]
        form = await request.form()
        try:
            mid = int(str(form.get("memory_id") or "").strip().lstrip("#"))
            res = await run_in_threadpool(db.memory_code_link, mid, ref, actor=user, relation=str(form.get("relation") or "mentions"))
            msg = f"Memory #{mid} {res['status']}"
            return RedirectResponse(f"/code/entity/{quote(ref)}?message=" + quote(msg), status_code=303)
        except (ValueError, ValidationError, ForbiddenError, KeyError) as exc:
            text = str(exc).strip("'\"") if not isinstance(exc, ValueError) else "Give a memory id"
            return RedirectResponse(f"/code/entity/{quote(ref)}?error=" + quote(text), status_code=303)

    return [
        Route("/code", code_home, methods=["GET"]),
        Route("/code/entity/{ref}", code_entity_page, methods=["GET"]),
        Route("/code/entity/{ref}/link", code_entity_link_form, methods=["POST"]),
        Route("/code/{space}/path", code_path_page, methods=["GET"]),
        Route("/code/{space}", code_space_page, methods=["GET"]),
        Route("/api/memories/{memory_id}/code-links", api_memory_code_links, methods=["GET"]),
        Route("/api/memories/{memory_id}/code-links", api_memory_code_link, methods=["POST"]),
        Route("/api/memories/{memory_id}/code-links/{ref}", api_memory_code_unlink, methods=["DELETE"]),
        Route("/api/memories/{memory_id}/code-suggestions", api_memory_code_suggest, methods=["GET"]),
        Route("/api/code-graph/{space}/stale-links", api_code_stale_links, methods=["GET"]),
        Route("/api/code/path", api_code_path, methods=["GET"]),
        Route("/api/code-graph/path", api_code_path, methods=["GET"]),
        Route("/api/code-graph/{space}/path", api_code_space_path, methods=["GET"]),
        Route("/api/code-graph/search", api_code_search, methods=["GET"]),
        Route("/api/code-graph/entity/{ref}", api_code_entity, methods=["GET"]),
        Route("/api/code-graph/entity/{ref}/neighbors", api_code_neighbors, methods=["GET"]),
        Route("/api/code-graph/entity/{ref}/impact", api_code_impact, methods=["GET"]),
        Route("/api/code-graph/{space}/search", api_code_space_search, methods=["GET"]),
        Route("/api/code-graph/{space}/changes", api_code_changes, methods=["GET"]),
        Route("/api/code-graph/{space}/communities", api_code_communities, methods=["GET"]),
        Route("/api/code-graph/{space}/god-nodes", api_code_god_nodes, methods=["GET"]),
        Route("/api/code-graph/{space}/endpoints", api_code_endpoints, methods=["GET"]),
        Route("/api/code-graph/{space}/ingest", api_code_ingest, methods=["POST"]),
        Route("/api/code-graph/{space}/status", api_code_status, methods=["GET"]),
    ]
