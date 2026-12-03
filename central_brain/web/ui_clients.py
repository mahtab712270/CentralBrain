"""Phase 11.6: company Q&A (/ask, /api/ask) and client records (/clients, /api/clients/{space})."""

from __future__ import annotations

from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.clients import STATUSES
from central_brain.db.database import Database
from central_brain.intelligence.company_qa import company_ask
from central_brain.models import ForbiddenError, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


def _source_li(s: dict) -> str:
    kind = s.get("kind")
    if kind == "decision":
        return (f'<li>[{s["n"]}] decision <a href="/decisions/{s["decision_id"]}">{_esc(s["title"])}</a>'
                f' · {_esc(s["space"])}</li>')
    if kind == "playbook":
        return (f'<li>[{s["n"]}] playbook <a href="/playbooks/{s["playbook_id"]}">{_esc(s["title"])}</a>'
                f' · {_esc(s["space"])} · <code>{_esc(s["citation"])}</code></li>')
    frm = s.get("from") or []
    return (f'<li>[{s["n"]}] <a href="/memories/{s["memory_id"]}">#{s["memory_id"]}</a> · {_esc(s["space"])} · '
            f'{_esc(s.get("category", ""))}{(" · from " + _esc(frm[0]["title"])) if frm else ""}</li>')


def create_client_routes(db: Database) -> list[Route]:
    async def api_ask(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        try:
            return JSONResponse(await run_in_threadpool(company_ask, db, q, user=user, source="api"))
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def ask_page(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        result_html = ""
        if q.strip():
            try:
                res = await run_in_threadpool(company_ask, db, q, user=user, source="ui")
            except ValidationError as exc:
                res = {"status": "error", "answer": str(exc), "sources": []}
            if res["status"] == "answered":
                srcs = "".join(_source_li(s) for s in res["sources"])
                kee = _kee_html(res.get("answer_structure"))
                result_html = (f'<div class="card shadow mb-3"><div class="card-body"><p style="white-space:pre-line">'
                               f'{_esc(res["answer"])}</p>{kee}<h3 class="h6">Sources</h3><ul class="small">{srcs}</ul>'
                               f'<p class="small text-muted mb-0">Searched {res["spaces_searched"]} spaces you can see.</p>'
                               '</div></div>')
            else:
                leads = "".join(f'<li><a href="/memories/{x["memory_id"]}">#{x["memory_id"]}</a> · {_esc(x["space"])}</li>'
                                for x in res.get("leads", []))
                result_html = (f'<div class="alert alert-secondary"><strong>{_esc(res["answer"])}</strong>'
                               + (f'<div class="small mt-2">Weak leads (not an answer):<ul>{leads}</ul></div>' if leads else "")
                               + "</div>")
        related = (res.get("decisions") or []) if q.strip() else []
        if related:
            items = "".join(
                f'<li><a href="/decisions/{d["decision_id"]}">{_esc(d["title"])}</a>'
                f' · {_esc(d["space"])}</li>'
                for d in related)
            result_html += ('<div class="card shadow mb-3"><div class="card-body">'
                            '<h3 class="h6">Related decisions</h3>'
                            f'<ul class="small mb-0">{items}</ul></div></div>')
        body = (f'<form class="mb-3" method="get" action="/ask"><div class="input-group">'
                f'<input class="form-control" name="q" value="{_esc(q)}" placeholder="Ask anything across your spaces" maxlength="500">'
                '<button class="btn btn-primary">Ask</button></div>'
                '<div class="form-text">Answers come only from confirmed memories you may see, with sources; otherwise '
                '"I don\'t know".</div></form>' + result_html)
        return HTMLResponse(_base("Ask", body, user=user))

    async def clients_list(request: Request) -> Response:
        user = _require_user(request)
        rows = "".join(
            f'<tr><td><a href="/clients/{quote(c["name"])}">{_esc(c["display_name"] or c["name"])}</a></td>'
            f'<td>{_esc(c["status"] or "no record yet")}</td><td>{_esc(c["industry"] or "")}</td><td>{c["memories"]}</td></tr>'
            for c in db.list_clients(user=user))
        body = ('<div class="card shadow"><div class="card-body"><table class="table table-sm mb-0"><thead><tr><th>Client</th>'
                f'<th>Status</th><th>Industry</th><th>Memories</th></tr></thead><tbody>{rows or "<tr><td colspan=4>No clients you can see.</td></tr>"}'
                '</tbody></table></div></div>')
        return HTMLResponse(_base("Clients", body, user=user))

    async def clients_show(request: Request) -> Response:
        user = _require_user(request)
        space = request.path_params["space"]
        try:
            rec = db.get_client_record(space, user=user)
        except ForbiddenError as exc:
            return HTMLResponse(_base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user), status_code=403)
        except KeyError:
            return HTMLResponse(_base("Not found", '<div class="alert alert-warning">No such client.</div>', user=user), status_code=404)
        f = rec["facts"]
        cats = ", ".join(f"{_esc(k)} {v}" for k, v in f["memories_by_category"].items()) or "none"
        recent = "".join(f'<li><a href="/memories/{d["memory_id"]}">#{d["memory_id"]}</a> {_esc(d["lead"])}</li>'
                         for d in f["recent_decisions"])
        conns = ", ".join(f'{_esc(c["name"])} ({_esc(c["kind"])}, {_esc(c["status"])})' for c in f["connectors"]) or "none"
        if rec["can_edit"]:
            opts = "".join(f'<option{" selected" if s == rec["status"] else ""}>{s}</option>' for s in STATUSES)

            def inp(name: str, label: str, val: str, ph: str = "") -> str:
                return (f'<div class="col-md-4"><label class="form-label small" for="{name}">{label}</label>'
                        f'<input class="form-control form-control-sm" id="{name}" name="{name}" value="{_esc(val or "")}" placeholder="{ph}"></div>')

            edit = (f'<form method="post" action="/clients/{quote(space)}" class="row g-2">'
                    + inp("display_name", "Display name", rec["display_name"], space)
                    + f'<div class="col-md-2"><label class="form-label small" for="status">Status</label><select class="form-select form-select-sm" id="status" name="status">{opts}</select></div>'
                    + inp("industry", "Industry", rec["industry"]) + inp("account_owner", "Account owner (username)", rec.get("account_owner") or "")
                    + inp("start_date", "Start date", rec["start_date"], "YYYY-MM-DD") + inp("renewal_date", "Renewal date", rec["renewal_date"], "YYYY-MM-DD")
                    + inp("tags", "Tags (comma separated)", ", ".join(rec.get("tags") or []))
                    + f'<div class="col-12"><label class="form-label small" for="services">Services</label><textarea class="form-control form-control-sm" id="services" name="services" rows="2">{_esc(rec["services"])}</textarea></div>'
                    + f'<div class="col-12"><label class="form-label small" for="notes">Notes (no personal data)</label><textarea class="form-control form-control-sm" id="notes" name="notes" rows="3">{_esc(rec["notes"])}</textarea></div>'
                    + '<div class="col-12"><button class="btn btn-sm btn-primary">Save record</button></div></form>')
        else:
            edit = (f'<dl class="row small mb-0"><dt class="col-sm-3">Status</dt><dd class="col-sm-9">{_esc(rec["status"])}</dd>'
                    f'<dt class="col-sm-3">Industry</dt><dd class="col-sm-9">{_esc(rec["industry"])}</dd>'
                    f'<dt class="col-sm-3">Services</dt><dd class="col-sm-9">{_esc(rec["services"])}</dd>'
                    f'<dt class="col-sm-3">Account owner</dt><dd class="col-sm-9">{_esc(rec.get("account_owner") or "")}</dd></dl>')
        body = (f'<div class="card shadow mb-4"><div class="card-body"><h2 class="h6">Record'
                f'{"" if rec["exists"] else " (not filled in yet)"}</h2>{edit}</div></div>'
                f'<div class="card shadow mb-4"><div class="card-body"><h2 class="h6">Facts from memory</h2><ul class="small mb-2">'
                f'<li>Memories: {cats}</li><li>Pending drafts: {f["pending_drafts"]}</li>'
                f'<li>Last activity: {_esc(str(f["last_activity"] or "never")[:16])}</li><li>Connectors: {conns}</li></ul>'
                f'<h3 class="h6">Recent decisions and rules</h3><ul class="small mb-0">{recent or "<li>none</li>"}</ul></div></div>')
        return HTMLResponse(_base(f"Client · {rec['display_name'] or space}", body, user=user,
                                  message=request.query_params.get("message", ""), error=request.query_params.get("error", "")))

    async def clients_save(request: Request) -> Response:
        user = _require_user(request)
        space = request.path_params["space"]
        form = await request.form()
        try:
            db.save_client_record(space, actor=user, **{k: str(v) for k, v in form.items()})
        except ForbiddenError as exc:
            return HTMLResponse(_base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user), status_code=403)
        except KeyError:
            return HTMLResponse(_base("Not found", "", user=user), status_code=404)
        except ValidationError as exc:
            return RedirectResponse(f"/clients/{quote(space)}?error=" + quote(str(exc)), status_code=303)
        return RedirectResponse(f"/clients/{quote(space)}?message=Saved", status_code=303)

    async def api_client_get(request: Request) -> Response:
        user = _require_user(request)
        try:
            return JSONResponse(db.get_client_record(request.path_params["space"], user=user))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_clients_list(request: Request) -> Response:
        user = _require_user(request)
        return JSONResponse({"clients": db.list_clients(user=user)})

    return [
        Route("/api/ask", api_ask, methods=["GET"]),
        Route("/ask", ask_page, methods=["GET"]),
        Route("/clients", clients_list, methods=["GET"]),
        Route("/clients/{space}", clients_show, methods=["GET"]),
        Route("/clients/{space}", clients_save, methods=["POST"]),
        Route("/api/clients", api_clients_list, methods=["GET"]),
        Route("/api/clients/{space}", api_client_get, methods=["GET"]),
    ]


def _kee_html(st: dict | None) -> str:
    """Phase 13.2: Known / Unknown / Contradictions from the grounded answer structure (evidence = Sources list)."""
    if not st:
        return ""

    def cite(c: str) -> str:
        if c.startswith("M-"):
            return f'<a href="/memories/{_esc(c[2:])}">{_esc(c)}</a>'
        if c.startswith("C-"):
            return f'<a href="/code/entity/{_esc(c)}">{_esc(c)}</a>'
        return _esc(c)

    known = "".join(f'<li>{_esc(k["claim"])} [{", ".join(cite(c) for c in k["cites"])}]</li>' for k in st.get("known", []))
    unknown = "".join(f"<li>{_esc(u)}</li>" for u in st.get("unknown", []))
    contra = "".join(f'<li>{cite(c["a"])} vs {cite(c["b"])}</li>' for c in st.get("contradictions", []))
    return ('<div class="small mb-2" data-kee="1">'
            + (f'<h3 class="h6 mb-1">Known <span class="badge bg-light text-dark">{_esc(st.get("confidence", ""))}</span>'
               f'</h3><ul class="mb-2">{known}</ul>' if known else "")
            + (f'<h3 class="h6 mb-1">Unknown</h3><ul class="mb-2">{unknown}</ul>' if unknown else "")
            + (f'<h3 class="h6 mb-1">Contradictions</h3><ul class="mb-2">{contra}</ul>' if contra else "")
            + "</div>")
