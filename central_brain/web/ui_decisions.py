"""Wave B 4.1.0: decision log pages and API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.db.decisions import STATUSES
from central_brain.models import ForbiddenError, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


def _csv_citations(rec: dict) -> str:
    parts = []
    for c in rec.get("citations") or []:
        quote = c.get("quote") or ""
        chunk = f"{c['kind']}|{c['ref']}"
        if quote:
            chunk += f"|{quote}"
        parts.append(chunk)
    return "; ".join(parts)


def _payload_from_form(form: dict[str, str]) -> dict:
    by = form.get("decided_by", "").strip()
    sid = form.get("supersedes_id", "").strip()
    return {
        "project": form.get("project", ""),
        "title": form.get("title", ""),
        "decided_on": form.get("decided_on", ""),
        "rationale": form.get("rationale", ""),
        "decided_by": int(by) if by.isdigit() else (by or None),
        "status": form.get("status", "proposed"),
        "supersedes_id": int(sid) if sid.isdigit() else (sid or None),
        "citations": form.get("citations", ""),
    }


def _payload_from_json(body: dict) -> dict:
    return {
        "project": body.get("project", ""),
        "title": body.get("title", ""),
        "decided_on": body.get("decided_on"),
        "rationale": body.get("rationale", ""),
        "decided_by": body.get("decided_by"),
        "status": body.get("status", "proposed"),
        "supersedes_id": body.get("supersedes_id"),
        "citations": body.get("citations"),
    }


def create_decision_routes(db: Database) -> list[Route]:
    async def api_decisions_list(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        project = request.query_params.get("project", "")
        status = request.query_params.get("status", "")
        try:
            limit = int(request.query_params.get("limit") or 100)
        except ValueError:
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        try:
            rows = await run_in_threadpool(
                db.list_decisions, user, q=q, project=project, status=status, limit=limit
            )
            return JSONResponse({"count": len(rows), "decisions": rows})
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_decisions_get(request: Request) -> Response:
        user = _require_user(request)
        try:
            decision_id = int(request.path_params["decision_id"])
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid id"}, status_code=400)
        try:
            rec = await run_in_threadpool(db.get_decision, decision_id, user=user)
            return JSONResponse(rec)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_decisions_create(request: Request) -> Response:
        user = _require_user(request)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "JSON body required"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON object required"}, status_code=400)
        try:
            rec = await run_in_threadpool(
                lambda: db.save_decision(user, **_payload_from_json(body))
            )
            return JSONResponse(rec, status_code=201)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)

    async def api_decisions_save(request: Request) -> Response:
        user = _require_user(request)
        try:
            decision_id = int(request.path_params["decision_id"])
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid id"}, status_code=400)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "JSON body required"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON object required"}, status_code=400)
        try:
            rec = await run_in_threadpool(
                lambda: db.save_decision(
                    user, decision_id=decision_id, **_payload_from_json(body)
                )
            )
            return JSONResponse(rec)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    def _spaces(user) -> list[str]:
        names = db.list_projects(user=user)
        return [p["name"] if isinstance(p, dict) else str(p) for p in names]

    def _form(rec: dict | None, user, error: str = "", can_edit: bool = False) -> str:
        r = rec or {
            "project": "",
            "title": "",
            "decided_on": "",
            "rationale": "",
            "decided_by": "",
            "status": "proposed",
            "supersedes_id": "",
            "citations": [],
        }
        action = f"/decisions/{r['id']}" if rec else "/decisions/new"
        opts = "".join(
            f'<option value="{s}"{" selected" if s == (r.get("status") or "proposed") else ""}>{s}</option>'
            for s in STATUSES
        )
        spaces = _spaces(user)
        space_opts = "".join(
            f'<option value="{_esc(n)}"{" selected" if n == (r.get("project") or "") else ""}>{_esc(n)}</option>'
            for n in spaces
        )
        if not can_edit and rec:
            cites = "".join(
                f'<li>{_esc(c["kind"])} · {_esc(c["ref"])}'
                + (f' — {_esc(c["quote"])}' if c.get("quote") else "")
                + "</li>"
                for c in r.get("citations") or []
            ) or "<li>none</li>"
            who = r.get("decided_by_name") or (str(r["decided_by"]) if r.get("decided_by") else "")
            return (
                f'<dl class="row small">'
                f'<dt class="col-sm-3">Space</dt><dd class="col-sm-9">{_esc(r.get("project") or "")}</dd>'
                f'<dt class="col-sm-3">Date</dt><dd class="col-sm-9">{_esc(r.get("decided_on") or "")}</dd>'
                f'<dt class="col-sm-3">Status</dt><dd class="col-sm-9">{_esc(r.get("status") or "")}</dd>'
                f'<dt class="col-sm-3">Decided by</dt><dd class="col-sm-9">{_esc(who)}</dd>'
                f'<dt class="col-sm-3">Supersedes</dt><dd class="col-sm-9">'
                + (
                    f'<a href="/decisions/{r["supersedes_id"]}">{r["supersedes_id"]}</a>'
                    if r.get("supersedes_id")
                    else "—"
                )
                + "</dd>"
                f'<dt class="col-sm-3">Rationale</dt><dd class="col-sm-9" style="white-space:pre-wrap">{_esc(r.get("rationale") or "")}</dd>'
                f'</dl><h3 class="h6">Citations</h3><ul class="small mb-0">{cites}</ul>'
            )
        err = f'<div class="alert alert-danger">{_esc(error)}</div>' if error else ""
        hint = (
            '<div class="form-text">Citations as <code>kind|ref</code> or '
            "<code>kind|ref|quote</code>, separated by semicolons. "
            "Kinds: memory, code, doc, url, playbook. Example: "
            "<code>memory|42|payable in 15 days</code>.</div>"
        )
        return (
            f"{err}<form method=\"post\" action=\"{action}\" class=\"row g-2\">"
            f'<div class="col-md-4"><label class="form-label small" for="project">Space</label>'
            f'<select class="form-select form-control-sm" id="project" name="project" required>{space_opts}</select></div>'
            f'<div class="col-md-6"><label class="form-label small" for="title">Title</label>'
            f'<input class="form-control form-control-sm" id="title" name="title" required '
            f'value="{_esc(r.get("title") or "")}"></div>'
            f'<div class="col-md-2"><label class="form-label small" for="status">Status</label>'
            f'<select class="form-select form-select-sm" id="status" name="status">{opts}</select></div>'
            f'<div class="col-md-3"><label class="form-label small" for="decided_on">Decided on</label>'
            f'<input class="form-control form-control-sm" id="decided_on" name="decided_on" type="date" '
            f'value="{_esc((r.get("decided_on") or "")[:10])}"></div>'
            f'<div class="col-md-3"><label class="form-label small" for="decided_by">Decided by (person id)</label>'
            f'<input class="form-control form-control-sm" id="decided_by" name="decided_by" '
            f'value="{_esc("" if r.get("decided_by") in (None, "") else r.get("decided_by"))}"></div>'
            f'<div class="col-md-3"><label class="form-label small" for="supersedes_id">Supersedes (id)</label>'
            f'<input class="form-control form-control-sm" id="supersedes_id" name="supersedes_id" '
            f'value="{_esc("" if r.get("supersedes_id") in (None, "") else r.get("supersedes_id"))}"></div>'
            f'<div class="col-12"><label class="form-label small" for="rationale">Rationale</label>'
            f'<textarea class="form-control form-control-sm" id="rationale" name="rationale" rows="4">'
            f'{_esc(r.get("rationale") or "")}</textarea></div>'
            f'<div class="col-12"><label class="form-label small" for="citations">Citations</label>'
            f'<input class="form-control form-control-sm" id="citations" name="citations" '
            f'value="{_esc(_csv_citations(r))}" placeholder="memory|123|short quote; code|C-45"></div>'
            f'<div class="col-12"><button class="btn btn-sm btn-primary">Save</button></div>'
            f"{hint}</form>"
        )

    async def decisions_list(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        project = request.query_params.get("project", "")
        status = request.query_params.get("status", "")
        try:
            rows = await run_in_threadpool(
                db.list_decisions, user, q=q, project=project, status=status, limit=200
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user),
                status_code=403,
            )
        body_rows = "".join(
            f'<tr><td><a href="/decisions/{r["id"]}">{_esc(r["title"])}</a></td>'
            f'<td>{_esc(r.get("project") or "")}</td>'
            f'<td>{_esc(r.get("decided_on") or "")}</td>'
            f'<td>{_esc(r.get("status") or "")}</td>'
            f'<td>{_esc(r.get("decided_by_name") or "")}</td></tr>'
            for r in rows
        ) or '<tr><td colspan="5">No decisions you can see yet.</td></tr>'
        can_create = any(db.can_edit_decision(user, n) for n in _spaces(user)) or user.is_org_admin
        new_link = (
            '<a class="btn btn-sm btn-primary" href="/decisions/new">New decision</a>'
            if can_create
            else ""
        )
        status_opts = '<option value="">any status</option>' + "".join(
            f'<option value="{s}"{" selected" if status == s else ""}>{s}</option>' for s in STATUSES
        )
        body = (
            f'<form class="row g-2 mb-3" method="get" action="/decisions">'
            f'<div class="col-md-4"><input class="form-control form-control-sm" name="q" value="{_esc(q)}" '
            f'placeholder="Search title or rationale"></div>'
            f'<div class="col-md-3"><input class="form-control form-control-sm" name="project" '
            f'value="{_esc(project)}" placeholder="Space"></div>'
            f'<div class="col-md-3"><select class="form-select form-select-sm" name="status">{status_opts}</select></div>'
            f'<div class="col-md-2 d-flex gap-2"><button class="btn btn-sm btn-outline-primary">Filter</button>'
            f"{new_link}</div></form>"
            f'<div class="card shadow"><div class="card-body"><table class="table table-sm mb-0">'
            f"<thead><tr><th>Title</th><th>Space</th><th>Date</th><th>Status</th><th>Decided by</th>"
            f"</tr></thead><tbody>{body_rows}</tbody></table></div></div>"
        )
        return HTMLResponse(
            _base(
                "Decisions",
                body,
                user=user,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
            )
        )

    async def decisions_new(request: Request) -> Response:
        user = _require_user(request)
        spaces = [n for n in _spaces(user) if db.can_edit_decision(user, n)]
        if not spaces and not user.is_org_admin:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    '<div class="alert alert-danger">You cannot create decisions.</div>',
                    user=user,
                ),
                status_code=403,
            )
        if request.method == "POST":
            form = await request.form()
            data = _payload_from_form({k: str(v) for k, v in form.items()})
            try:
                rec = await run_in_threadpool(lambda: db.save_decision(user, **data))
                return RedirectResponse(
                    f"/decisions/{rec['id']}?message={quote('Decision saved')}",
                    status_code=303,
                )
            except (ValidationError, ForbiddenError) as exc:
                stub: dict[str, Any] = {**{k: ("" if v is None else v) for k, v in data.items()}, "citations": []}
                body = (
                    '<div class="card shadow"><div class="card-body"><h2 class="h6">New decision</h2>'
                    + _form(stub, user, error=str(exc), can_edit=True)
                    + "</div></div>"
                )
                return HTMLResponse(_base("New decision", body, user=user), status_code=400)
        body = (
            '<div class="card shadow"><div class="card-body"><h2 class="h6">New decision</h2>'
            + _form(None, user, can_edit=True)
            + "</div></div>"
        )
        return HTMLResponse(_base("New decision", body, user=user))

    async def decisions_show(request: Request) -> Response:
        user = _require_user(request)
        try:
            decision_id = int(request.path_params["decision_id"])
        except (TypeError, ValueError):
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">No such decision.</div>', user=user),
                status_code=404,
            )
        try:
            rec = await run_in_threadpool(db.get_decision, decision_id, user=user)
        except KeyError:
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">No such decision.</div>', user=user),
                status_code=404,
            )
        if request.method == "POST":
            form = await request.form()
            data = _payload_from_form({k: str(v) for k, v in form.items()})
            try:
                rec = await run_in_threadpool(
                    lambda: db.save_decision(user, decision_id=decision_id, **data)
                )
                return RedirectResponse(
                    f"/decisions/{rec['id']}?message={quote('Decision saved')}",
                    status_code=303,
                )
            except (ValidationError, ForbiddenError) as exc:
                body = (
                    f'<p class="small"><a href="/decisions">All decisions</a></p>'
                    f'<div class="card shadow"><div class="card-body"><h2 class="h5">{_esc(rec["title"])}</h2>'
                    + _form(rec, user, error=str(exc), can_edit=rec.get("can_edit", False))
                    + "</div></div>"
                )
                return HTMLResponse(
                    _base(f"Decision · {rec['title']}", body, user=user), status_code=400
                )
        body = (
            f'<p class="small"><a href="/decisions">All decisions</a></p>'
            f'<div class="card shadow"><div class="card-body"><h2 class="h5">{_esc(rec["title"])}</h2>'
            + _form(rec, user, can_edit=rec.get("can_edit", False))
            + "</div></div>"
        )
        return HTMLResponse(
            _base(
                f"Decision · {rec['title']}",
                body,
                user=user,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
            )
        )

    return [
        Route("/api/decisions", api_decisions_list, methods=["GET"]),
        Route("/api/decisions", api_decisions_create, methods=["POST"]),
        Route("/api/decisions/{decision_id:int}", api_decisions_get, methods=["GET"]),
        Route("/api/decisions/{decision_id:int}", api_decisions_save, methods=["PATCH", "POST"]),
        Route("/decisions", decisions_list, methods=["GET"]),
        Route("/decisions/new", decisions_new, methods=["GET", "POST"]),
        Route("/decisions/{decision_id:int}", decisions_show, methods=["GET", "POST"]),
    ]
