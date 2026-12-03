"""Wave B 4.3.0: SOP playbook pages and API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.db.playbooks import STATUSES
from central_brain.models import ForbiddenError, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


def _payload(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "project": str(body.get("project") or ""),
        "slug": str(body.get("slug") or ""),
        "title": str(body.get("title") or ""),
        "body": str(body.get("body") or ""),
        "summary": str(body.get("summary") or ""),
        "publish": str(body.get("publish") or "").lower() in {"1", "true", "on", "yes"}
        if not isinstance(body.get("publish"), bool)
        else bool(body.get("publish")),
    }


def create_playbook_routes(db: Database) -> list[Route]:
    def _err_json(exc: Exception) -> Response:
        if isinstance(exc, KeyError):
            return JSONResponse({"error": "not found"}, status_code=404)
        if isinstance(exc, ForbiddenError):
            return JSONResponse({"error": str(exc)}, status_code=403)
        return JSONResponse({"error": str(exc)}, status_code=400)

    async def _json_body(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception as exc:
            raise ValidationError("JSON body required") from exc
        if not isinstance(body, dict):
            raise ValidationError("JSON object required")
        return body

    async def api_playbooks_list(request: Request) -> Response:
        user = _require_user(request)
        try:
            limit = int(request.query_params.get("limit") or 100)
            rows = await run_in_threadpool(
                db.list_playbooks, user,
                project=request.query_params.get("project", ""),
                q=request.query_params.get("q", ""),
                status=request.query_params.get("status", ""), limit=limit,
            )
            return JSONResponse({"count": len(rows), "playbooks": rows})
        except (ValueError, ValidationError, ForbiddenError) as exc:
            return _err_json(exc)

    async def api_playbooks_get(request: Request) -> Response:
        user = _require_user(request)
        ver = request.query_params.get("version")
        try:
            rec = await run_in_threadpool(
                db.get_playbook, int(request.path_params["playbook_id"]), user=user,
                version=int(ver) if ver else None,
            )
            return JSONResponse(rec)
        except (KeyError, ValueError, ValidationError) as exc:
            return _err_json(exc)

    async def api_playbooks_create(request: Request) -> Response:
        user = _require_user(request)
        try:
            data = _payload(await _json_body(request))
            rec = await run_in_threadpool(lambda: db.save_playbook(user, **data))
            return JSONResponse(rec, status_code=201)
        except (KeyError, ValidationError, ForbiddenError) as exc:
            return _err_json(exc)

    async def api_playbooks_save(request: Request) -> Response:
        user = _require_user(request)
        pid = int(request.path_params["playbook_id"])
        try:
            data = _payload(await _json_body(request))
            data.pop("project", None)
            data.pop("slug", None)
            rec = await run_in_threadpool(lambda: db.save_playbook(user, playbook_id=pid, **data))
            return JSONResponse(rec)
        except (KeyError, ValidationError, ForbiddenError) as exc:
            return _err_json(exc)

    async def api_playbooks_publish(request: Request) -> Response:
        user = _require_user(request)
        pid = int(request.path_params["playbook_id"])
        ver = request.query_params.get("version")
        try:
            rec = await run_in_threadpool(
                lambda: db.publish_playbook(user, pid, version=int(ver) if ver else None)
            )
            return JSONResponse(rec)
        except (KeyError, ValueError, ValidationError, ForbiddenError) as exc:
            return _err_json(exc)

    async def api_playbooks_retire(request: Request) -> Response:
        user = _require_user(request)
        try:
            rec = await run_in_threadpool(db.retire_playbook, user, int(request.path_params["playbook_id"]))
            return JSONResponse(rec)
        except (KeyError, ValidationError, ForbiddenError) as exc:
            return _err_json(exc)

    def _writable(user) -> list[str]:
        names = [p["name"] if isinstance(p, dict) else str(p) for p in db.list_projects(user=user)]
        return [n for n in names if db.can_edit_playbook(user, n)]

    def _form(user, rec: dict | None = None, error: str = "") -> str:
        r = rec or {}
        err = f'<div class="alert alert-danger">{_esc(error)}</div>' if error else ""
        action = f"/playbooks/{r['id']}" if r.get("id") else "/playbooks/new"
        space = (
            f'<div class="col-md-4"><label class="form-label small">Space</label>'
            f'<input class="form-control form-control-sm" value="{_esc(r["project"])}" disabled></div>'
            if r.get("id")
            else '<div class="col-md-4"><label class="form-label small" for="project">Space</label>'
            '<select class="form-select form-select-sm" id="project" name="project" required>'
            + "".join(
                f'<option value="{_esc(n)}"{" selected" if n == r.get("project") else ""}>{_esc(n)}</option>'
                for n in _writable(user)
            )
            + "</select></div>"
        )
        slug = (
            ""
            if r.get("id")
            else f'<div class="col-md-3"><label class="form-label small" for="slug">Slug (optional)</label>'
            f'<input class="form-control form-control-sm" id="slug" name="slug" value="{_esc(r.get("slug") or "")}"></div>'
        )
        return (
            f'{err}<form method="post" action="{action}" class="row g-2">{space}'
            f'<div class="col-md-5"><label class="form-label small" for="title">Title</label>'
            f'<input class="form-control form-control-sm" id="title" name="title" required value="{_esc(r.get("title") or "")}"></div>'
            f"{slug}"
            f'<div class="col-12"><label class="form-label small" for="summary">Summary (one line)</label>'
            f'<input class="form-control form-control-sm" id="summary" name="summary" value="{_esc(r.get("summary") or "")}"></div>'
            f'<div class="col-12"><label class="form-label small" for="body">Steps (Markdown)</label>'
            f'<textarea class="form-control form-control-sm" id="body" name="body" rows="14" required>{_esc(r.get("body") or "")}</textarea></div>'
            '<div class="col-12 d-flex gap-3 align-items-center"><button class="btn btn-sm btn-primary">Save new version</button>'
            '<label class="small"><input type="checkbox" name="publish" value="1"> publish this version</label></div></form>'
        )

    async def playbooks_list(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        project = request.query_params.get("project", "")
        status = request.query_params.get("status", "")
        try:
            rows = await run_in_threadpool(db.list_playbooks, user, project=project, q=q, status=status, limit=200)
        except (ForbiddenError, ValidationError) as exc:
            return HTMLResponse(
                _base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user),
                status_code=403 if isinstance(exc, ForbiddenError) else 400,
            )
        trs = "".join(
            f'<tr><td><a href="/playbooks/{r["id"]}">{_esc(r["title"])}</a>'
            f'<div class="small text-muted">{_esc(r["summary"])}</div></td><td>{_esc(r["project"])}</td>'
            f'<td>{_esc(r["status"])}</td><td>{_esc(r["citation"])}</td></tr>'
            for r in rows
        ) or '<tr><td colspan="4">No playbooks you can see yet.</td></tr>'
        new = '<a class="btn btn-sm btn-primary" href="/playbooks/new">New playbook</a>' if _writable(user) else ""
        st = '<option value="">any status</option>' + "".join(
            f'<option value="{s}"{" selected" if status == s else ""}>{s}</option>' for s in STATUSES
        )
        body = (
            '<form class="row g-2 mb-3" method="get" action="/playbooks">'
            f'<div class="col-md-4"><input class="form-control form-control-sm" name="q" value="{_esc(q)}" placeholder="Search playbooks"></div>'
            f'<div class="col-md-3"><input class="form-control form-control-sm" name="project" value="{_esc(project)}" placeholder="Space"></div>'
            f'<div class="col-md-3"><select class="form-select form-select-sm" name="status">{st}</select></div>'
            f'<div class="col-md-2 d-flex gap-2"><button class="btn btn-sm btn-outline-primary">Filter</button>{new}</div></form>'
            '<div class="card shadow"><div class="card-body p-0"><table class="table table-sm mb-0">'
            "<thead><tr><th>Playbook</th><th>Space</th><th>Status</th><th>Cite as</th></tr></thead>"
            f"<tbody>{trs}</tbody></table></div></div>"
        )
        return HTMLResponse(_base("Playbooks", body, user=user, message=request.query_params.get("message", "")))

    async def playbooks_new(request: Request) -> Response:
        user = _require_user(request)
        if request.method == "POST":
            form = await request.form()
            data = _payload({k: str(v) for k, v in form.items()})
            try:
                rec = await run_in_threadpool(lambda: db.save_playbook(user, **data))
                return RedirectResponse(f"/playbooks/{rec['id']}?message={quote('Playbook saved')}", status_code=303)
            except (ValidationError, ForbiddenError) as exc:
                body = ('<div class="card shadow"><div class="card-body"><h2 class="h6">New playbook</h2>'
                        + _form(user, data, error=str(exc)) + "</div></div>")
                return HTMLResponse(_base("New playbook", body, user=user), status_code=400)
        body = ('<div class="card shadow"><div class="card-body"><h2 class="h6">New playbook</h2>'
                + _form(user) + "</div></div>")
        return HTMLResponse(_base("New playbook", body, user=user))

    async def playbooks_show(request: Request) -> Response:
        user = _require_user(request)
        pid = int(request.path_params["playbook_id"])
        ver = request.query_params.get("version")
        notfound = HTMLResponse(
            _base("Not found", '<div class="alert alert-warning">No such playbook.</div>', user=user), status_code=404
        )
        try:
            rec = await run_in_threadpool(db.get_playbook, pid, user=user, version=int(ver) if ver else None)
        except (KeyError, ValueError):
            return notfound
        if request.method == "POST":
            if not rec["can_edit"]:
                return HTMLResponse(_base("Forbidden", '<div class="alert alert-danger">Read only.</div>', user=user), status_code=403)
            form = await request.form()
            data = _payload({k: str(v) for k, v in form.items()})
            data.pop("project", None)
            data.pop("slug", None)
            try:
                await run_in_threadpool(lambda: db.save_playbook(user, playbook_id=pid, **data))
                return RedirectResponse(f"/playbooks/{pid}?message={quote('New version saved')}", status_code=303)
            except (ValidationError, ForbiddenError) as exc:
                rec = {**rec, **data}
                return HTMLResponse(
                    _base("Playbook", f'<div class="card shadow"><div class="card-body">{_form(user, rec, error=str(exc))}</div></div>', user=user),
                    status_code=400,
                )
        hist = "".join(
            f'<li><a href="/playbooks/{pid}?version={v["version"]}">v{v["version"]}</a> · '
            f'{"published " + _esc(v["published_at"][:10]) if v["published"] else "draft"}</li>'
            for v in rec["versions"]
        )
        actions = ""
        if rec["can_edit"] and rec["status"] != "retired":
            pub = ""
            latest = rec["versions"][0]["version"] if rec["versions"] else None
            target = rec["version"] if (rec["version"] and rec["version"] != rec["current_version"]) else (
                latest if latest and latest != rec["current_version"] else None
            )
            if target:
                pub = (f'<form method="post" action="/playbooks/{pid}/publish?version={target}" class="d-inline">'
                       f'<button class="btn btn-sm btn-success">Publish v{target}</button></form> ')
            actions = (pub + f'<form method="post" action="/playbooks/{pid}/retire" class="d-inline">'
                       '<button class="btn btn-sm btn-outline-danger">Retire</button></form>')
        edit = (
            '<div class="card shadow mt-3"><div class="card-body"><h3 class="h6">Edit (saves a new version)</h3>'
            + _form(user, rec) + "</div></div>"
            if rec["can_edit"] and rec["status"] != "retired" else ""
        )
        body = (
            '<p class="small"><a href="/playbooks">All playbooks</a></p>'
            f'<div class="card shadow"><div class="card-body"><h2 class="h5">{_esc(rec["title"])}</h2>'
            f'<p class="small text-muted mb-2">{_esc(rec["project"])} · {_esc(rec["status"])} · '
            f'<code>{_esc(rec["citation"])}</code></p>'
            f'<p class="small">{_esc(rec["summary"])}</p>'
            f'<pre class="small" style="white-space:pre-wrap">{_esc(rec.get("body") or "")}</pre>'
            f'<div>{actions}</div><h3 class="h6 mt-3">Versions</h3><ul class="small mb-0">{hist}</ul></div></div>{edit}'
        )
        return HTMLResponse(_base(f"Playbook · {rec['title']}", body, user=user,
                                  message=request.query_params.get("message", ""),
                                  error=request.query_params.get("error", "")))

    async def playbooks_publish(request: Request) -> Response:
        user = _require_user(request)
        pid = int(request.path_params["playbook_id"])
        ver = request.query_params.get("version")
        try:
            await run_in_threadpool(lambda: db.publish_playbook(user, pid, version=int(ver) if ver else None))
        except KeyError:
            return RedirectResponse(f"/playbooks?error={quote('not found')}", status_code=303)
        except (ValueError, ValidationError, ForbiddenError) as exc:
            return RedirectResponse(f"/playbooks/{pid}?error={quote(str(exc))}", status_code=303)
        return RedirectResponse(f"/playbooks/{pid}?message={quote('Published')}", status_code=303)

    async def playbooks_retire(request: Request) -> Response:
        user = _require_user(request)
        pid = int(request.path_params["playbook_id"])
        try:
            await run_in_threadpool(db.retire_playbook, user, pid)
        except KeyError:
            return RedirectResponse(f"/playbooks?error={quote('not found')}", status_code=303)
        except (ValidationError, ForbiddenError) as exc:
            return RedirectResponse(f"/playbooks/{pid}?error={quote(str(exc))}", status_code=303)
        return RedirectResponse(f"/playbooks?message={quote('Playbook retired')}", status_code=303)

    return [
        Route("/api/playbooks", api_playbooks_list, methods=["GET"]),
        Route("/api/playbooks", api_playbooks_create, methods=["POST"]),
        Route("/api/playbooks/{playbook_id:int}", api_playbooks_get, methods=["GET"]),
        Route("/api/playbooks/{playbook_id:int}", api_playbooks_save, methods=["PATCH", "POST"]),
        Route("/api/playbooks/{playbook_id:int}/publish", api_playbooks_publish, methods=["POST"]),
        Route("/api/playbooks/{playbook_id:int}/retire", api_playbooks_retire, methods=["POST"]),
        Route("/playbooks", playbooks_list, methods=["GET"]),
        Route("/playbooks/new", playbooks_new, methods=["GET", "POST"]),
        Route("/playbooks/{playbook_id:int}", playbooks_show, methods=["GET", "POST"]),
        Route("/playbooks/{playbook_id:int}/publish", playbooks_publish, methods=["POST"]),
        Route("/playbooks/{playbook_id:int}/retire", playbooks_retire, methods=["POST"]),
    ]
