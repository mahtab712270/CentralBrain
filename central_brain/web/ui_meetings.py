"""Wave B 4.2.0: meeting ingest pages and API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.intelligence.meeting_extract import MAX_BYTES
from central_brain.models import ForbiddenError, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


async def _read_upload(item: Any) -> tuple[bytes | None, str]:
    if isinstance(item, UploadFile) and (item.filename or ""):
        data = await item.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValidationError("file is too large (limit 2 MB)")
        return data, item.filename or ""
    return None, ""


async def _ingest_payload(request: Request) -> dict[str, Any]:
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/form-data") or ctype.startswith(
        "application/x-www-form-urlencoded"
    ):
        form = await request.form()
        data, filename = await _read_upload(form.get("file"))
        text = str(form.get("text") or "")
        if data is None and not text.strip():
            raise ValidationError("paste the notes or choose a file")
        return {
            "project": str(form.get("project") or ""),
            "title": str(form.get("title") or ""),
            "occurred_on": str(form.get("occurred_on") or "") or None,
            "source_name": filename or str(form.get("source_name") or ""),
            "media_type": str(form.get("media_type") or ""),
            "data": data if data is not None else text,
        }
    try:
        body = await request.json()
    except Exception as exc:
        raise ValidationError("JSON body or form upload required") from exc
    if not isinstance(body, dict):
        raise ValidationError("JSON object required")
    text = str(body.get("text") or "")
    if not text.strip():
        raise ValidationError("text is required")
    return {
        "project": str(body.get("project") or ""),
        "title": str(body.get("title") or ""),
        "occurred_on": body.get("occurred_on") or None,
        "source_name": str(body.get("source_name") or ""),
        "media_type": str(body.get("media_type") or ""),
        "data": text,
    }


def create_meeting_routes(db: Database) -> list[Route]:
    async def api_meetings_list(request: Request) -> Response:
        user = _require_user(request)
        try:
            limit = int(request.query_params.get("limit") or 100)
        except ValueError:
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        try:
            rows = await run_in_threadpool(
                db.list_meetings,
                user,
                q=request.query_params.get("q", ""),
                project=request.query_params.get("project", ""),
                limit=limit,
            )
            return JSONResponse({"count": len(rows), "meetings": rows})
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_meetings_get(request: Request) -> Response:
        user = _require_user(request)
        try:
            rec = await run_in_threadpool(
                db.get_meeting, int(request.path_params["meeting_id"]), user=user
            )
            return JSONResponse(rec)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)

    async def api_meetings_create(request: Request) -> Response:
        user = _require_user(request)
        try:
            payload = await _ingest_payload(request)
            rec = await run_in_threadpool(lambda: db.ingest_meeting(user, **payload))
            return JSONResponse(rec, status_code=201)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_meeting_item_decision(request: Request) -> Response:
        user = _require_user(request)
        mid = int(request.path_params["meeting_id"])
        iid = int(request.path_params["item_id"])
        try:
            rec = await run_in_threadpool(db.promote_meeting_item, user, mid, iid)
            return JSONResponse(rec, status_code=201)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    def _writable_spaces(user) -> list[str]:
        names = [p["name"] if isinstance(p, dict) else str(p) for p in db.list_projects(user=user)]
        return [n for n in names if db.can_ingest_meeting(user, n)]

    def _form(user, values: dict[str, Any] | None = None, error: str = "") -> str:
        v = values or {}
        err = f'<div class="alert alert-danger">{_esc(error)}</div>' if error else ""
        opts = "".join(
            f'<option value="{_esc(n)}"{" selected" if n == v.get("project") else ""}>{_esc(n)}</option>'
            for n in _writable_spaces(user)
        )
        text = v.get("data") if isinstance(v.get("data"), str) else ""
        return (
            f'{err}<form method="post" action="/meetings/new" enctype="multipart/form-data" class="row g-2">'
            f'<div class="col-md-4"><label class="form-label small" for="project">Space</label>'
            f'<select class="form-select form-select-sm" id="project" name="project" required>{opts}</select></div>'
            f'<div class="col-md-5"><label class="form-label small" for="title">Title</label>'
            f'<input class="form-control form-control-sm" id="title" name="title" '
            f'value="{_esc(v.get("title") or "")}" placeholder="Weekly sync"></div>'
            f'<div class="col-md-3"><label class="form-label small" for="occurred_on">Date</label>'
            f'<input class="form-control form-control-sm" type="date" id="occurred_on" name="occurred_on" '
            f'value="{_esc(v.get("occurred_on") or "")}"></div>'
            f'<div class="col-12"><label class="form-label small" for="file">File (.txt, .md, .vtt, .docx, up to 2 MB)</label>'
            f'<input class="form-control form-control-sm" type="file" id="file" name="file" '
            f'accept=".txt,.md,.markdown,.vtt,.docx"></div>'
            f'<div class="col-12"><label class="form-label small" for="text">…or paste notes / transcript</label>'
            f'<textarea class="form-control form-control-sm" id="text" name="text" rows="10">{_esc(text)}</textarea></div>'
            f'<div class="col-12"><button class="btn btn-sm btn-primary">Ingest</button></div>'
            '<div class="form-text">The Memory Firewall checks the text first. Lines such as '
            "<code>Decision: …</code>, <code>Action: … @owner by 2026-12-31</code>, or bullets under "
            "“Decisions” / “Action items” become <b>drafts</b> that a person confirms.</div></form>"
        )

    async def meetings_list(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        project = request.query_params.get("project", "")
        try:
            rows = await run_in_threadpool(db.list_meetings, user, q=q, project=project, limit=200)
        except ForbiddenError as exc:
            return HTMLResponse(
                _base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user),
                status_code=403,
            )
        body_rows = "".join(
            f'<tr><td><a href="/meetings/{r["id"]}">{_esc(r["title"])}</a>'
            f'<div class="small text-muted">{_esc(r["snippet"])}</div></td>'
            f'<td>{_esc(r["project"])}</td><td>{_esc(r["occurred_on"])}</td>'
            f'<td>{r.get("decisions", 0)} / {r.get("actions", 0)}</td>'
            f'<td>{_esc(r["firewall_status"])}</td></tr>'
            for r in rows
        ) or '<tr><td colspan="5">No meetings you can see yet.</td></tr>'
        new_link = (
            '<a class="btn btn-sm btn-primary" href="/meetings/new">Add meeting</a>'
            if _writable_spaces(user)
            else ""
        )
        body = (
            f'<form class="row g-2 mb-3" method="get" action="/meetings">'
            f'<div class="col-md-5"><input class="form-control form-control-sm" name="q" value="{_esc(q)}" '
            f'placeholder="Search meeting notes"></div>'
            f'<div class="col-md-3"><input class="form-control form-control-sm" name="project" '
            f'value="{_esc(project)}" placeholder="Space"></div>'
            f'<div class="col-md-4 d-flex gap-2"><button class="btn btn-sm btn-outline-primary">Search</button>'
            f"{new_link}</div></form>"
            '<div class="card shadow"><div class="card-body p-0"><table class="table table-sm mb-0">'
            "<thead><tr><th>Meeting</th><th>Space</th><th>Date</th><th>Decisions / actions</th>"
            f"<th>Firewall</th></tr></thead><tbody>{body_rows}</tbody></table></div></div>"
        )
        return HTMLResponse(
            _base("Meetings", body, user=user, message=request.query_params.get("message", ""))
        )

    async def meetings_new(request: Request) -> Response:
        user = _require_user(request)
        if request.method == "POST":
            values: dict[str, Any] = {}
            try:
                values = await _ingest_payload(request)
                rec = await run_in_threadpool(lambda: db.ingest_meeting(user, **values))
                n = len(rec.get("items") or [])
                return RedirectResponse(
                    f"/meetings/{rec['id']}?message={quote(f'Meeting stored; {n} draft(s) to review')}",
                    status_code=303,
                )
            except (ValidationError, ForbiddenError) as exc:
                body = (
                    '<div class="card shadow"><div class="card-body"><h2 class="h6">Add meeting</h2>'
                    + _form(user, values, error=str(exc))
                    + "</div></div>"
                )
                return HTMLResponse(_base("Add meeting", body, user=user), status_code=400)
        body = (
            '<div class="card shadow"><div class="card-body"><h2 class="h6">Add meeting</h2>'
            + _form(user)
            + "</div></div>"
        )
        return HTMLResponse(_base("Add meeting", body, user=user))

    async def meetings_show(request: Request) -> Response:
        user = _require_user(request)
        mid = int(request.path_params["meeting_id"])
        try:
            rec = await run_in_threadpool(db.get_meeting, mid, user=user)
        except KeyError:
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">No such meeting.</div>', user=user),
                status_code=404,
            )
        rows = []
        for i in rec["items"]:
            draft = (
                f'<a href="/memories/drafts/{i["draft_id"]}">draft {i["draft_id"]}</a> · {_esc(i["draft_status"])}'
                if i["draft_id"]
                else "—"
            )
            action = ""
            if i["kind"] == "decision":
                if i["decision_id"]:
                    action = f'<a href="/decisions/{i["decision_id"]}">decision {i["decision_id"]}</a>'
                elif rec["can_edit"]:
                    action = (
                        f'<form method="post" action="/meetings/{mid}/items/{i["id"]}/decision" class="d-inline">'
                        '<button class="btn btn-sm btn-outline-secondary">Propose decision</button></form>'
                    )
            rows.append(
                f'<tr><td>{_esc(i["kind"])}</td><td>{_esc(i["text"])}</td><td>{_esc(i["owner"])}</td>'
                f'<td>{_esc(i["due_on"])}</td><td>{draft}</td><td>{action}</td></tr>'
            )
        items = "".join(rows) or '<tr><td colspan="6">No decisions or action items found.</td></tr>'
        fw = _esc(rec["firewall_status"]) + (
            f' — {_esc(rec["firewall_notes"])}' if rec.get("firewall_notes") else ""
        )
        body = (
            '<p class="small"><a href="/meetings">All meetings</a></p>'
            f'<div class="card shadow mb-3"><div class="card-body"><h2 class="h5">{_esc(rec["title"])}</h2>'
            f'<dl class="row small mb-0"><dt class="col-sm-2">Space</dt><dd class="col-sm-10">{_esc(rec["project"])}</dd>'
            f'<dt class="col-sm-2">Date</dt><dd class="col-sm-10">{_esc(rec["occurred_on"] or "—")}</dd>'
            f'<dt class="col-sm-2">Source</dt><dd class="col-sm-10">{_esc(rec["source_name"] or rec["media_type"])}</dd>'
            f'<dt class="col-sm-2">Firewall</dt><dd class="col-sm-10">{fw}</dd></dl></div></div>'
            '<div class="card shadow mb-3"><div class="card-body p-0"><table class="table table-sm mb-0">'
            "<thead><tr><th>Kind</th><th>Text</th><th>Owner</th><th>Due</th><th>Draft</th><th></th></tr></thead>"
            f"<tbody>{items}</tbody></table></div></div>"
            '<div class="card shadow"><div class="card-body"><h3 class="h6">Text</h3>'
            f'<pre class="small mb-0" style="white-space:pre-wrap">{_esc(rec["body"])}</pre></div></div>'
        )
        return HTMLResponse(
            _base(
                f"Meeting · {rec['title']}",
                body,
                user=user,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
            )
        )

    async def meeting_item_decision(request: Request) -> Response:
        user = _require_user(request)
        mid = int(request.path_params["meeting_id"])
        iid = int(request.path_params["item_id"])
        try:
            rec = await run_in_threadpool(db.promote_meeting_item, user, mid, iid)
        except KeyError:
            return RedirectResponse(f"/meetings?error={quote('not found')}", status_code=303)
        except (ValidationError, ForbiddenError) as exc:
            return RedirectResponse(f"/meetings/{mid}?error={quote(str(exc))}", status_code=303)
        return RedirectResponse(
            f"/decisions/{rec['id']}?message={quote('Proposed decision created from the meeting')}",
            status_code=303,
        )

    return [
        Route("/api/meetings", api_meetings_list, methods=["GET"]),
        Route("/api/meetings", api_meetings_create, methods=["POST"]),
        Route("/api/meetings/{meeting_id:int}", api_meetings_get, methods=["GET"]),
        Route(
            "/api/meetings/{meeting_id:int}/items/{item_id:int}/decision",
            api_meeting_item_decision,
            methods=["POST"],
        ),
        Route("/meetings", meetings_list, methods=["GET"]),
        Route("/meetings/new", meetings_new, methods=["GET", "POST"]),
        Route("/meetings/{meeting_id:int}", meetings_show, methods=["GET"]),
        Route(
            "/meetings/{meeting_id:int}/items/{item_id:int}/decision",
            meeting_item_decision,
            methods=["POST"],
        ),
    ]
