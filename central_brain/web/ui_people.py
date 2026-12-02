"""Wave B 4.0.0: people directory pages and API."""

from __future__ import annotations

from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.db.people import STATUSES
from central_brain.models import ForbiddenError, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


def _csv_projects(person: dict) -> str:
    return ", ".join(
        f"{p['project']}:{p['relationship']}" for p in person.get("projects") or []
    )


def _csv_teams(person: dict) -> str:
    return ", ".join(
        f"{t.get('team_slug') or t.get('slug')}:{t['team_role']}"
        for t in person.get("teams") or []
    )


def _csv_expertise(person: dict) -> str:
    parts = []
    for e in person.get("expertise") or []:
        if e.get("source") and e["source"] != "manual":
            continue
        topic = e.get("topic") or ""
        proj = e.get("project") or ""
        parts.append(f"{topic}@{proj}" if proj else topic)
    return ", ".join(parts)


def _payload_from_form(form: dict[str, str]) -> dict:
    return {
        "display_name": form.get("display_name", ""),
        "role_title": form.get("role_title", ""),
        "status": form.get("status", "active"),
        "email": form.get("email", ""),
        "notes": form.get("notes", ""),
        "username": form.get("username", ""),
        "projects": form.get("projects", ""),
        "teams": form.get("teams", ""),
        "expertise": form.get("expertise", ""),
    }


def _payload_from_json(body: dict) -> dict:
    return {
        "display_name": body.get("display_name", ""),
        "role_title": body.get("role_title", ""),
        "status": body.get("status", "active"),
        "email": body.get("email", ""),
        "notes": body.get("notes", ""),
        "username": body.get("username"),
        "projects": body.get("projects"),
        "teams": body.get("teams"),
        "expertise": body.get("expertise"),
    }


def create_people_routes(db: Database) -> list[Route]:
    async def api_people_list(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        team = request.query_params.get("team", "")
        project = request.query_params.get("project", "")
        status = request.query_params.get("status", "")
        try:
            limit = int(request.query_params.get("limit") or 100)
        except ValueError:
            return JSONResponse({"error": "limit must be an integer"}, status_code=400)
        try:
            rows = await run_in_threadpool(
                db.list_people, user, q=q, team=team, project=project, status=status, limit=limit
            )
            return JSONResponse({"count": len(rows), "people": rows})
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_people_get(request: Request) -> Response:
        user = _require_user(request)
        try:
            person_id = int(request.path_params["person_id"])
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid id"}, status_code=400)
        try:
            rec = await run_in_threadpool(db.get_person, person_id, user=user)
            return JSONResponse(rec)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_people_create(request: Request) -> Response:
        user = _require_user(request)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "JSON body required"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON object required"}, status_code=400)
        try:
            rec = await run_in_threadpool(
                lambda: db.save_person(user, **_payload_from_json(body))
            )
            return JSONResponse(rec, status_code=201)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_people_save(request: Request) -> Response:
        user = _require_user(request)
        try:
            person_id = int(request.path_params["person_id"])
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
                lambda: db.save_person(user, person_id=person_id, **_payload_from_json(body))
            )
            return JSONResponse(rec)
        except KeyError:
            return JSONResponse({"error": "not found"}, status_code=404)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    def _form(person: dict | None, error: str = "", can_edit: bool = False) -> str:
        p = person or {
            "display_name": "",
            "role_title": "",
            "status": "active",
            "email": "",
            "notes": "",
            "username": "",
            "projects": [],
            "teams": [],
            "expertise": [],
        }
        action = f"/people/{p['id']}" if person else "/people/new"
        opts = "".join(
            f'<option value="{s}"{" selected" if s == (p.get("status") or "active") else ""}>{s}</option>'
            for s in STATUSES
        )
        if not can_edit and person:
            teams = ", ".join(
                f'{_esc(t.get("team_name") or t.get("team_slug"))} ({_esc(t["team_role"])})'
                for t in p.get("teams") or []
            ) or "none"
            projects = ", ".join(
                f'{_esc(x["project"])} ({_esc(x["relationship"])})' for x in p.get("projects") or []
            ) or "none"
            expert = "".join(
                f'<li>{_esc(e["topic"])} · {_esc(e.get("source") or "manual")}'
                + (f' · {_esc(e["project"])}' if e.get("project") else "")
                + (f' · {_esc(e["evidence_ref"])}' if e.get("evidence_ref") else "")
                + "</li>"
                for e in p.get("expertise") or []
            ) or "<li>none yet</li>"
            return (
                f'<dl class="row small">'
                f'<dt class="col-sm-3">Role</dt><dd class="col-sm-9">{_esc(p.get("role_title") or "")}</dd>'
                f'<dt class="col-sm-3">Status</dt><dd class="col-sm-9">{_esc(p.get("status") or "")}</dd>'
                f'<dt class="col-sm-3">Email</dt><dd class="col-sm-9">{_esc(p.get("email") or "")}</dd>'
                f'<dt class="col-sm-3">Login</dt><dd class="col-sm-9">{_esc(p.get("username") or "")}</dd>'
                f'<dt class="col-sm-3">Teams</dt><dd class="col-sm-9">{teams}</dd>'
                f'<dt class="col-sm-3">Projects</dt><dd class="col-sm-9">{projects}</dd>'
                f'<dt class="col-sm-3">Notes</dt><dd class="col-sm-9" style="white-space:pre-wrap">{_esc(p.get("notes") or "")}</dd>'
                f'</dl><h3 class="h6">Expertise / who knows what</h3><ul class="small mb-0">{expert}</ul>'
            )
        err = f'<div class="alert alert-danger">{_esc(error)}</div>' if error else ""
        hint = (
            '<div class="form-text">Projects as <code>Name:relationship</code> (member, lead, account, expert), '
            "comma separated. Teams as <code>slug:role</code> (member or lead). "
            "Expertise as <code>topic</code> or <code>topic@Project</code>, comma separated. "
            "Only org admins can set the login username.</div>"
        )
        return (
            f"{err}<form method=\"post\" action=\"{action}\" class=\"row g-2\">"
            f'<div class="col-md-4"><label class="form-label small" for="display_name">Display name</label>'
            f'<input class="form-control form-control-sm" id="display_name" name="display_name" required '
            f'value="{_esc(p.get("display_name") or "")}"></div>'
            f'<div class="col-md-4"><label class="form-label small" for="role_title">Role / title</label>'
            f'<input class="form-control form-control-sm" id="role_title" name="role_title" '
            f'value="{_esc(p.get("role_title") or "")}"></div>'
            f'<div class="col-md-2"><label class="form-label small" for="status">Status</label>'
            f'<select class="form-select form-select-sm" id="status" name="status">{opts}</select></div>'
            f'<div class="col-md-4"><label class="form-label small" for="email">Email</label>'
            f'<input class="form-control form-control-sm" id="email" name="email" type="email" '
            f'value="{_esc(p.get("email") or "")}"></div>'
            f'<div class="col-md-4"><label class="form-label small" for="username">Linked login (username)</label>'
            f'<input class="form-control form-control-sm" id="username" name="username" '
            f'value="{_esc(p.get("username") or "")}"></div>'
            f'<div class="col-12"><label class="form-label small" for="projects">Projects</label>'
            f'<input class="form-control form-control-sm" id="projects" name="projects" '
            f'value="{_esc(_csv_projects(p))}" placeholder="Acme:lead, Studio:member"></div>'
            f'<div class="col-12"><label class="form-label small" for="teams">Teams</label>'
            f'<input class="form-control form-control-sm" id="teams" name="teams" '
            f'value="{_esc(_csv_teams(p))}" placeholder="platform:member"></div>'
            f'<div class="col-12"><label class="form-label small" for="expertise">Expertise (manual)</label>'
            f'<input class="form-control form-control-sm" id="expertise" name="expertise" '
            f'value="{_esc(_csv_expertise(p))}" placeholder="invoicing@Acme, video editing"></div>'
            f'<div class="col-12"><label class="form-label small" for="notes">Notes</label>'
            f'<textarea class="form-control form-control-sm" id="notes" name="notes" rows="3">'
            f'{_esc(p.get("notes") or "")}</textarea></div>'
            f'<div class="col-12"><button class="btn btn-sm btn-primary">Save</button></div>'
            f"{hint}</form>"
        )

    async def people_list(request: Request) -> Response:
        user = _require_user(request)
        q = request.query_params.get("q", "")
        team = request.query_params.get("team", "")
        project = request.query_params.get("project", "")
        status = request.query_params.get("status", "")
        rows = await run_in_threadpool(
            db.list_people, user, q=q, team=team, project=project, status=status, limit=200
        )
        body_rows = "".join(
            f'<tr><td><a href="/people/{r["id"]}">{_esc(r["display_name"])}</a></td>'
            f'<td>{_esc(r.get("role_title") or "")}</td>'
            f'<td>{_esc(r.get("status") or "")}</td>'
            f'<td>{_esc(", ".join(p["project"] for p in r.get("projects") or []))}</td>'
            f'<td>{_esc(", ".join((t.get("team_name") or t.get("team_slug") or "") for t in r.get("teams") or []))}</td>'
            f'<td class="small">{_esc(", ".join(e["topic"] for e in (r.get("expertise") or [])[:4]))}</td>'
            f"</tr>"
            for r in rows
        ) or '<tr><td colspan="6">No people you can see yet.</td></tr>'
        can_create = db.can_edit_people(user)
        new_link = (
            '<a class="btn btn-sm btn-primary" href="/people/new">New person</a>'
            if can_create
            else ""
        )
        status_opts = '<option value="">any status</option>' + "".join(
            f'<option value="{s}"{" selected" if status == s else ""}>{s}</option>' for s in STATUSES
        )
        body = (
            f'<form class="row g-2 mb-3" method="get" action="/people">'
            f'<div class="col-md-4"><input class="form-control form-control-sm" name="q" value="{_esc(q)}" '
            f'placeholder="Search name, role, email"></div>'
            f'<div class="col-md-2"><input class="form-control form-control-sm" name="project" '
            f'value="{_esc(project)}" placeholder="Project"></div>'
            f'<div class="col-md-2"><input class="form-control form-control-sm" name="team" '
            f'value="{_esc(team)}" placeholder="Team slug"></div>'
            f'<div class="col-md-2"><select class="form-select form-select-sm" name="status">{status_opts}</select></div>'
            f'<div class="col-md-2 d-flex gap-2"><button class="btn btn-sm btn-outline-primary">Filter</button>'
            f"{new_link}</div></form>"
            f'<div class="card shadow"><div class="card-body"><table class="table table-sm mb-0">'
            f"<thead><tr><th>Name</th><th>Role</th><th>Status</th><th>Projects</th><th>Teams</th>"
            f"<th>Knows</th></tr></thead><tbody>{body_rows}</tbody></table></div></div>"
        )
        return HTMLResponse(
            _base(
                "People",
                body,
                user=user,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
            )
        )

    async def people_new(request: Request) -> Response:
        user = _require_user(request)
        if not db.can_edit_people(user):
            return HTMLResponse(
                _base(
                    "Forbidden",
                    '<div class="alert alert-danger">You cannot create people records.</div>',
                    user=user,
                ),
                status_code=403,
            )
        if request.method == "POST":
            form = await request.form()
            data = _payload_from_form({k: str(v) for k, v in form.items()})
            try:
                rec = await run_in_threadpool(lambda: db.save_person(user, **data))
                return RedirectResponse(
                    f"/people/{rec['id']}?message={quote('Person saved')}", status_code=303
                )
            except (ValidationError, ForbiddenError) as exc:
                stub = {**data, "projects": [], "teams": [], "expertise": []}
                body = (
                    '<div class="card shadow"><div class="card-body"><h2 class="h6">New person</h2>'
                    + _form(stub, error=str(exc), can_edit=True)
                    + "</div></div>"
                )
                return HTMLResponse(_base("New person", body, user=user), status_code=400)
        body = (
            '<div class="card shadow"><div class="card-body"><h2 class="h6">New person</h2>'
            + _form(None, can_edit=True)
            + "</div></div>"
        )
        return HTMLResponse(_base("New person", body, user=user))

    async def people_show(request: Request) -> Response:
        user = _require_user(request)
        try:
            person_id = int(request.path_params["person_id"])
        except (TypeError, ValueError):
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">No such person.</div>', user=user),
                status_code=404,
            )
        try:
            rec = await run_in_threadpool(db.get_person, person_id, user=user)
        except KeyError:
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">No such person.</div>', user=user),
                status_code=404,
            )
        if request.method == "POST":
            form = await request.form()
            data = _payload_from_form({k: str(v) for k, v in form.items()})
            try:
                rec = await run_in_threadpool(
                    lambda: db.save_person(user, person_id=person_id, **data)
                )
                return RedirectResponse(
                    f"/people/{rec['id']}?message={quote('Person saved')}", status_code=303
                )
            except (ValidationError, ForbiddenError) as exc:
                body = (
                    f'<p class="small"><a href="/people">All people</a></p>'
                    f'<div class="card shadow"><div class="card-body"><h2 class="h5">{_esc(rec["display_name"])}</h2>'
                    + _form(rec, error=str(exc), can_edit=rec.get("can_edit", False))
                    + "</div></div>"
                )
                return HTMLResponse(
                    _base(f"Person · {rec['display_name']}", body, user=user), status_code=400
                )
        derived = [e for e in rec.get("expertise") or [] if e.get("source") in ("memory", "code")]
        derived_html = ""
        if derived:
            items = "".join(
                f'<li>{_esc(e["topic"])} · {_esc(e["source"])}'
                + (f' · {_esc(e["project"])}' if e.get("project") else "")
                + (f' · {_esc(e["evidence_ref"])}' if e.get("evidence_ref") else "")
                + "</li>"
                for e in derived
            )
            derived_html = (
                f'<div class="card shadow mt-3"><div class="card-body">'
                f'<h3 class="h6">Derived from memories and code you can see</h3>'
                f'<ul class="small mb-0">{items}</ul></div></div>'
            )
        body = (
            f'<p class="small"><a href="/people">All people</a></p>'
            f'<div class="card shadow"><div class="card-body"><h2 class="h5">{_esc(rec["display_name"])}</h2>'
            + _form(rec, can_edit=rec.get("can_edit", False))
            + "</div></div>"
            + derived_html
        )
        return HTMLResponse(
            _base(
                f"Person · {rec['display_name']}",
                body,
                user=user,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
            )
        )

    return [
        Route("/api/people", api_people_list, methods=["GET"]),
        Route("/api/people", api_people_create, methods=["POST"]),
        Route("/api/people/{person_id:int}", api_people_get, methods=["GET"]),
        Route("/api/people/{person_id:int}", api_people_save, methods=["PATCH", "POST"]),
        Route("/people", people_list, methods=["GET"]),
        Route("/people/new", people_new, methods=["GET", "POST"]),
        Route("/people/{person_id:int}", people_show, methods=["GET", "POST"]),
    ]
