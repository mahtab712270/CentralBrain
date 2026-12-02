"""Phase 11.1 Teams UI and memory promote.

* ``/admin/teams``            – org admins: all teams, create, seed defaults; leads: their teams.
* ``/teams/{slug}``           – members and grants; a lead manages members of their own team.
* ``/projects/{id}/kind``     – org admins set a space kind (client/shared/team/private).
* ``/memories/{id}/promote``  – copy a memory into another space (Editor on the target).
* ``/api/memories/{id}/promote`` – JSON variant for API clients and bots.

Handlers re-check permissions; ``rbac.ENDPOINT_PERMISSIONS`` gates first.
"""

from __future__ import annotations

from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain import rbac
from central_brain.db.database import Database
from central_brain.db.teams import SPACE_KINDS, TEAM_KINDS, teams_enabled
from central_brain.models import ForbiddenError, User, ValidationError
from central_brain.web.caps import ROLE_LABELS
from central_brain.web.ui import _base, _esc, _require_user

SCOPE_LABELS = dict(rbac.PROJECT_ROLE_LABELS)
KIND_LABELS = {"client": "Client", "shared": "Shared", "team": "Team", "private": "Private"}


def _forbidden(user: User | None, msg: str) -> Response:
    return HTMLResponse(
        _base("Forbidden", f'<div class="alert alert-danger">{_esc(msg)}</div>', user=user),
        status_code=403,
    )


def _back(path: str, *, message: str = "", error: str = "") -> RedirectResponse:
    q = ""
    if message:
        q = "?message=" + quote(message)
    elif error:
        q = "?error=" + quote(error)
    return RedirectResponse(path + q, status_code=303)


def _scope_opts(selected: str = "read", *, blank: bool = False) -> str:
    opts = '<option value="">(same)</option>' if blank else ""
    return opts + "".join(
        f'<option value="{k}"{" selected" if k == selected else ""}>{_esc(v)}</option>'
        for k, v in SCOPE_LABELS.items()
    )


def _flag_banner() -> str:
    if teams_enabled():
        return ""
    return (
        '<div class="alert alert-info small">Team grants are <strong>off</strong> '
        "(<code>CENTRALBRAIN_TEAMS</code>). You can prepare teams and grants now; they give "
        "access only after the owner switches them on. Private spaces work either way.</div>"
    )


def space_kind_badge(kind: str) -> str:
    return f'<span class="badge text-bg-light border cb-space-kind">{_esc(KIND_LABELS.get(kind, kind))}</span>'


def create_team_routes(db: Database) -> list[Route]:
    async def admin_teams_get(request: Request) -> Response:
        user = _require_user(request)
        if user.is_service:
            return _forbidden(user, "Bots use the API.")
        mine = {t["slug"]: t for t in db.user_teams(user.id)}
        teams = db.list_teams()
        if not user.is_org_admin:
            teams = [t for t in teams if t["slug"] in mine]
        rows = []
        for t in teams:
            role = mine.get(t["slug"], {}).get("team_role", "")
            rows.append(
                f'<tr><td><a href="/teams/{_esc(t["slug"])}"><strong>{_esc(t["slug"])}</strong></a></td>'
                f'<td>{_esc(t["name"])}</td><td>{_esc(t["kind"])}</td>'
                f'<td>{_esc(t["member_count"])}</td><td>{_esc(t["grant_count"])}</td>'
                f'<td>{_esc(role or "—")}</td></tr>'
            )
        admin_forms = ""
        if user.is_org_admin:
            kind_opts = "".join(f'<option value="{k}">{k}</option>' for k in TEAM_KINDS)
            admin_forms = f"""
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">New team</h2>
  <form method="post" action="/admin/teams" class="row g-2 align-items-end">
    <div class="col-md-3"><label class="form-label small" for="slug">Slug</label>
      <input class="form-control form-control-sm" id="slug" name="slug" pattern="[a-z0-9][a-z0-9-]*" required></div>
    <div class="col-md-4"><label class="form-label small" for="name">Name</label>
      <input class="form-control form-control-sm" id="name" name="name"></div>
    <div class="col-md-3"><label class="form-label small" for="kind">Kind</label>
      <select class="form-select form-select-sm" id="kind" name="kind">{kind_opts}</select></div>
    <div class="col-md-2"><button class="btn btn-sm btn-primary w-100" type="submit">Create</button></div>
  </form>
  <hr>
  <form method="post" action="/admin/teams/seed" onsubmit="return confirm('Create the recommended teams, spaces and grants? Existing ones are kept.');">
    <button class="btn btn-sm btn-outline-primary" type="submit">Create recommended teams &amp; spaces</button>
    <span class="small text-muted ms-2">owners, content, dev, coordination; Studio, team-content, team-dev, team-coordination.</span>
  </form>
</div></div>"""
        body = (
            '<h1 class="h3 mb-1 text-gray-800">Teams</h1>'
            '<p class="text-muted small">A user\'s role on a space is the highest of their own membership and their teams\' grants. '
            "Bots stay capped at Editor.</p>"
            + _flag_banner()
            + '<div class="card shadow mb-4"><div class="card-body"><div class="table-responsive">'
            '<table class="table table-sm align-middle mb-0"><thead><tr><th>Team</th><th>Name</th><th>Kind</th>'
            "<th>Members</th><th>Grants</th><th>Your role</th></tr></thead>"
            f"<tbody>{''.join(rows) or '<tr><td colspan=6 class=text-muted>No teams.</td></tr>'}</tbody></table>"
            "</div></div></div>" + admin_forms
        )
        return HTMLResponse(
            _base("Teams", body, user=user, message=request.query_params.get("message", ""),
                  error=request.query_params.get("error", ""))
        )

    async def admin_teams_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            team = db.create_team(
                str(form.get("slug", "")), str(form.get("name", "")),
                kind=str(form.get("kind", "team") or "team"), actor=user,
            )
        except (ValidationError, ValueError) as exc:
            return _back("/admin/teams", error=str(exc))
        return _back(f"/teams/{team['slug']}", message="Team created")

    async def admin_teams_seed(request: Request) -> Response:
        user = _require_user(request)
        out = db.seed_default_spaces(actor=user)
        msg = f"Teams added: {len(out['teams'])}; spaces added: {len(out['spaces'])}; grants added: {out['grants']}"
        return _back("/admin/teams", message=msg)

    async def teams_show(request: Request) -> Response:
        user = _require_user(request)
        slug = str(request.path_params["slug"])
        team = db.get_team(slug)
        if team is None:
            return HTMLResponse(_base("Not found", '<div class="alert alert-warning">Team not found.</div>', user=user),
                                status_code=404)
        members = db.list_team_members(slug)
        is_member = any(int(m["id"]) == user.id for m in members)
        if not (user.is_org_admin or is_member) or user.is_service:
            return _forbidden(user, "Forbidden: not a member of this team")
        can_members = db.can_manage_team_members(user, slug)
        can_grants = user.is_org_admin
        rows = []
        for m in members:
            act = ""
            if can_members and (user.is_org_admin or m["team_role"] != "lead"):
                act = (
                    f'<form method="post" action="/teams/{_esc(slug)}/members/{_esc(m["id"])}/remove" class="d-inline">'
                    '<button class="btn btn-sm btn-outline-danger" type="submit">Remove</button></form>'
                )
            rows.append(
                f"<tr><td>{_esc(m['username'])}</td><td>{_esc(ROLE_LABELS.get(m['role'], m['role']))}</td>"
                f"<td>{_esc(m['team_role'])}</td><td>{act}</td></tr>"
            )
        grants = db.list_team_grants(slug=slug)
        grows = []
        for g in grants:
            act = ""
            if can_grants:
                act = (
                    f'<form method="post" action="/teams/{_esc(slug)}/grants/remove" class="d-inline">'
                    f'<input type="hidden" name="project" value="{_esc(g["project"])}">'
                    '<button class="btn btn-sm btn-outline-danger" type="submit">Remove</button></form>'
                )
            lead = SCOPE_LABELS.get(g["lead_scope"] or "", "—")
            grows.append(
                f"<tr><td>{_esc(g['project'])}</td><td>{_esc(SCOPE_LABELS.get(g['scope'], g['scope']))}</td>"
                f"<td>{_esc(lead)}</td><td>{act}</td></tr>"
            )
        add_member = ""
        if can_members:
            existing = {int(m["id"]) for m in members}
            opts = "".join(
                f'<option value="{_esc(u["id"])}">{_esc(u["username"])} ({_esc(ROLE_LABELS.get(u["role"], u["role"]))})</option>'
                for u in db.list_users()
                if u["status"] == "active" and int(u["id"]) not in existing
                and (user.is_super_admin or u["role"] != rbac.ROLE_SUPER_ADMIN)
            )
            role_opts = '<option value="member">member</option>' + (
                '<option value="lead">lead</option>' if user.is_org_admin else ""
            )
            add_member = f"""
<form method="post" action="/teams/{_esc(slug)}/members" class="row g-2 align-items-end mt-2">
  <div class="col-md-6"><label class="form-label small" for="user_id">User</label>
    <select class="form-select form-select-sm" id="user_id" name="user_id" required><option value="">Select</option>{opts}</select></div>
  <div class="col-md-3"><label class="form-label small" for="team_role">Team role</label>
    <select class="form-select form-select-sm" id="team_role" name="team_role">{role_opts}</select></div>
  <div class="col-md-3"><button class="btn btn-sm btn-primary w-100" type="submit">Add</button></div>
</form>"""
        grant_form = ""
        if can_grants:
            spaces = [p for p in db.list_projects(None) if p.get("kind") != "private"]
            popts = "".join(
                f'<option value="{_esc(p["name"])}">{_esc(p["name"])} ({_esc(KIND_LABELS.get(p.get("kind", "client"), ""))})</option>'
                for p in spaces
            )
            grant_form = f"""
<form method="post" action="/teams/{_esc(slug)}/grants" class="row g-2 align-items-end mt-2">
  <div class="col-md-4"><label class="form-label small" for="project">Space</label>
    <select class="form-select form-select-sm" id="project" name="project" required>{popts}</select></div>
  <div class="col-md-3"><label class="form-label small" for="scope">Members get</label>
    <select class="form-select form-select-sm" id="scope" name="scope">{_scope_opts()}</select></div>
  <div class="col-md-3"><label class="form-label small" for="lead_scope">Leads get</label>
    <select class="form-select form-select-sm" id="lead_scope" name="lead_scope">{_scope_opts("", blank=True)}</select></div>
  <div class="col-md-2"><button class="btn btn-sm btn-primary w-100" type="submit">Grant</button></div>
</form>
<form method="post" action="/teams/{_esc(slug)}/delete" class="mt-3" onsubmit="return confirm('Delete team {_esc(slug)}? Members lose its grants.');">
  <button class="btn btn-sm btn-outline-danger" type="submit">Delete team</button></form>"""
        body = f"""
<h1 class="h3 mb-1 text-gray-800">Team {_esc(team['name'])} <small class="text-muted">({_esc(slug)})</small></h1>
<p class="small text-muted">Kind: {_esc(team['kind'])}. <a href="/admin/teams">All teams</a></p>
{_flag_banner()}
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">Members</h2>
  <table class="table table-sm align-middle"><thead><tr><th>User</th><th>Global role</th><th>Team role</th><th></th></tr></thead>
  <tbody>{''.join(rows) or '<tr><td colspan=4 class=text-muted>No members.</td></tr>'}</tbody></table>
  {add_member}
</div></div>
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">Space grants</h2>
  <table class="table table-sm align-middle"><thead><tr><th>Space</th><th>Members</th><th>Leads</th><th></th></tr></thead>
  <tbody>{''.join(grows) or '<tr><td colspan=4 class=text-muted>No grants.</td></tr>'}</tbody></table>
  {grant_form}
</div></div>"""
        return HTMLResponse(
            _base(f"Team {slug}", body, user=user, message=request.query_params.get("message", ""),
                  error=request.query_params.get("error", ""))
        )

    async def teams_member_add(request: Request) -> Response:
        user = _require_user(request)
        slug = str(request.path_params["slug"])
        form = await request.form()
        try:
            uid = int(str(form.get("user_id", "0") or "0"))
            target = db.get_user_by_id(uid)
            if target is not None and target.is_super_admin and not user.is_super_admin:
                raise ForbiddenError("Forbidden: only a super_admin can manage a super_admin")
            db.add_team_member(slug, uid, str(form.get("team_role", "member") or "member"), actor=user)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        except (KeyError, ValidationError, ValueError) as exc:
            return _back(f"/teams/{slug}", error=str(exc))
        return _back(f"/teams/{slug}", message="Member saved")

    async def teams_member_remove(request: Request) -> Response:
        user = _require_user(request)
        slug = str(request.path_params["slug"])
        try:
            db.remove_team_member(slug, int(request.path_params["user_id"]), actor=user)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        except KeyError as exc:
            return _back("/admin/teams", error=str(exc))
        return _back(f"/teams/{slug}", message="Member removed")

    async def teams_grant_set(request: Request) -> Response:
        user = _require_user(request)
        slug = str(request.path_params["slug"])
        form = await request.form()
        try:
            db.set_team_grant(slug, str(form.get("project", "")), str(form.get("scope", "read")),
                              str(form.get("lead_scope", "") or "") or None, actor=user)
        except (KeyError, ValidationError, ValueError) as exc:
            return _back(f"/teams/{slug}", error=str(exc))
        return _back(f"/teams/{slug}", message="Grant saved")

    async def teams_grant_remove(request: Request) -> Response:
        user = _require_user(request)
        slug = str(request.path_params["slug"])
        form = await request.form()
        try:
            db.remove_team_grant(slug, str(form.get("project", "")), actor=user)
        except KeyError as exc:
            return _back("/admin/teams", error=str(exc))
        return _back(f"/teams/{slug}", message="Grant removed")

    async def teams_delete(request: Request) -> Response:
        user = _require_user(request)
        db.delete_team(str(request.path_params["slug"]), actor=user)
        return _back("/admin/teams", message="Team deleted")

    async def projects_kind_set(request: Request) -> Response:
        user = _require_user(request)
        project = db.get_project(int(request.path_params["project_id"]))
        if project is None:
            return _back("/projects", error="Project not found")
        form = await request.form()
        kind = str(form.get("kind", "") or "")
        try:
            if kind not in SPACE_KINDS:
                raise ValidationError("Invalid space kind")
            db.set_project_kind(project.name, kind, actor=user)
        except ValidationError as exc:
            return _back(f"/projects/{project.id}", error=str(exc))
        return _back(f"/projects/{project.id}", message=f"Space kind set to {kind}")

    def _promote(user: User, memory_id: int, target: str):
        return db.promote_memory(memory_id, target, user=user)

    async def memories_promote(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        form = await request.form()
        target = str(form.get("target", "") or "").strip()
        try:
            new = _promote(user, memory_id, target)
        except KeyError:
            return HTMLResponse(_base("Not found", '<div class="alert alert-warning">Memory not found.</div>', user=user),
                                status_code=404)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        except (ValidationError, ValueError) as exc:
            return _back(f"/memories/{memory_id}", error=str(exc))
        from central_brain.models import MemoryDraft

        if isinstance(new, MemoryDraft):
            return _back(f"/memories/{memory_id}", message=f"Draft #{new.id} created in {target} for review")
        return _back(f"/memories/{new.id}", message=f"Promoted to {target}")

    async def api_memory_promote(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        target = str((payload or {}).get("target", "") or "").strip()
        try:
            new = _promote(user, memory_id, target)
        except KeyError:
            return JSONResponse({"error": "Memory not found"}, status_code=404)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        from central_brain.models import MemoryDraft

        if isinstance(new, MemoryDraft):
            return JSONResponse({"draft": new.to_dict(), "review_required": True, "promoted_from": memory_id},
                                status_code=202)
        return JSONResponse({"memory": new.to_dict(), "promoted_from": memory_id}, status_code=201)

    return [
        Route("/admin/teams", admin_teams_get, methods=["GET"]),
        Route("/admin/teams", admin_teams_post, methods=["POST"]),
        Route("/admin/teams/seed", admin_teams_seed, methods=["POST"]),
        Route("/teams/{slug}", teams_show, methods=["GET"]),
        Route("/teams/{slug}/members", teams_member_add, methods=["POST"]),
        Route("/teams/{slug}/members/{user_id:int}/remove", teams_member_remove, methods=["POST"]),
        Route("/teams/{slug}/grants", teams_grant_set, methods=["POST"]),
        Route("/teams/{slug}/grants/remove", teams_grant_remove, methods=["POST"]),
        Route("/teams/{slug}/delete", teams_delete, methods=["POST"]),
        Route("/projects/{project_id:int}/kind", projects_kind_set, methods=["POST"]),
        Route("/memories/{memory_id:int}/promote", memories_promote, methods=["POST"]),
        Route("/api/memories/{memory_id:int}/promote", api_memory_promote, methods=["POST"]),
    ]
