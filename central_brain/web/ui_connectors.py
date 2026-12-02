"""Phase 11.3 Connectors UI.

* ``/admin/connectors``              – admins: all connectors + create; Project admins: theirs.
* ``/connectors/{id}``               – status, runs, items with reasons (never content).
* ``/connectors/{id}/sync|pause|resume`` – admins or the target space's Project admin.
* ``/connectors/{id}/delete``        – admins (drafts and memories already made are kept).
"""

from __future__ import annotations

from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.capabilities.connectors import pipeline
from central_brain.capabilities.connectors.folder import allowed_roots
from central_brain.db.database import Database
from central_brain.models import ForbiddenError, User, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


def _forbidden(user: User | None, msg: str) -> Response:
    return HTMLResponse(_base("Forbidden", f'<div class="alert alert-danger">{_esc(msg)}</div>', user=user),
                        status_code=403)


def _back(path: str, *, message: str = "", error: str = "") -> RedirectResponse:
    q = "?message=" + quote(message) if message else ("?error=" + quote(error) if error else "")
    return RedirectResponse(path + q, status_code=303)


def _counts(c: dict) -> str:
    keys = ("files", "drafted", "updated", "duplicate", "near_duplicate", "rejected", "redacted", "skipped", "errors", "deleted")
    return " · ".join(f"{k.replace('_', ' ')} {c[k]}" for k in keys if c.get(k))


def create_connector_routes(db: Database) -> list[Route]:
    async def admin_connectors_get(request: Request) -> Response:
        user = _require_user(request)
        if user.is_service:
            return _forbidden(user, "Bots use the API.")
        rows = []
        for c in db.list_connectors(user=user):
            badge = ('<span class="badge text-bg-success">Active</span>' if c["status"] == "active"
                     else '<span class="badge text-bg-secondary">Paused</span>')
            err = f'<br><span class="small text-danger">{_esc(c["last_error"][:120])}</span>' if c["last_error"] else ""
            rows.append(
                f'<tr><td><a href="/connectors/{c["id"]}"><strong>{_esc(c["name"])}</strong></a></td>'
                f'<td>{_esc(c["kind"])}</td><td>{_esc(c["project"])}</td><td>{badge}{err}</td>'
                f'<td>{_esc(c["schedule"])}</td><td class="small">{_esc((c["last_sync_at"] or "never")[:16].replace("T", " "))}</td>'
                f'<td>{_esc(c["item_count"])} items · {_esc(c["drafted_count"])} drafted</td></tr>'
            )
        form = ""
        if user.is_org_admin:
            roots = ", ".join(str(r) for r in allowed_roots())
            projects = "".join(f'<option value="{_esc(p["name"])}">{_esc(p["name"])}</option>'
                               for p in db.list_projects(user=user))
            form = f"""
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">New folder connector</h2>
  <p class="small text-muted mb-2">Read-only. Allowed roots: <code>{_esc(roots)}</code>. Created <strong>paused</strong>;
    everything it finds arrives as drafts for review.</p>
  <form method="post" action="/admin/connectors" class="row g-2 align-items-end">
    <div class="col-md-3"><label class="form-label small" for="name">Name</label>
      <input class="form-control form-control-sm" id="name" name="name" required></div>
    <div class="col-md-3"><label class="form-label small" for="path">Folder (inside the root)</label>
      <input class="form-control form-control-sm" id="path" name="path" required placeholder="SOPs"></div>
    <div class="col-md-2"><label class="form-label small" for="project">Target space</label>
      <select class="form-select form-select-sm" id="project" name="project">{projects}</select></div>
    <div class="col-md-2"><label class="form-label small" for="schedule">Schedule</label>
      <input class="form-control form-control-sm" id="schedule" name="schedule" value="manual" title="manual or every:N minutes"></div>
    <div class="col-md-2"><label class="form-label small" for="include">File types</label>
      <input class="form-control form-control-sm" id="include" name="include" value="md,txt,docx,pdf,html"></div>
    <div class="col-md-2"><label class="form-label small" for="rate_per_min">Chunks / min</label>
      <input class="form-control form-control-sm" id="rate_per_min" name="rate_per_min" value="60"></div>
    <div class="col-md-2"><label class="form-label small" for="max_items">Files / run</label>
      <input class="form-control form-control-sm" id="max_items" name="max_items" value="200"></div>
    <div class="col-md-2"><button class="btn btn-sm btn-primary w-100" type="submit">Create (paused)</button></div>
  </form>
</div></div>
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">New GitHub or Google Drive connector</h2>
  <p class="small text-muted mb-2">Read-only. Put the credential file in <code>data/secrets/</code> first and give its file name
    (GitHub: a fine-grained token with Contents read-only; Drive: JSON with client_id, client_secret, refresh_token
    for scope drive.readonly). The value is never shown.</p>
  <form method="post" action="/admin/connectors" class="row g-2 align-items-end">
    <div class="col-md-2"><label class="form-label small" for="kind2">Kind</label>
      <select class="form-select form-select-sm" id="kind2" name="kind"><option value="github">GitHub</option><option value="gdrive">Google Drive</option><option value="gmail">Gmail (one label only)</option></select></div>
    <div class="col-md-2"><label class="form-label small" for="name2">Name</label>
      <input class="form-control form-control-sm" id="name2" name="name" required></div>
    <div class="col-md-3"><label class="form-label small" for="source">Repo (owner/name), Drive folder ID or Gmail label</label>
      <input class="form-control form-control-sm" id="source" name="source" required></div>
    <div class="col-md-2"><label class="form-label small" for="project2">Target space</label>
      <select class="form-select form-select-sm" id="project2" name="project">{projects}</select></div>
    <div class="col-md-2"><label class="form-label small" for="secret_ref">Secret file</label>
      <input class="form-control form-control-sm" id="secret_ref" name="secret_ref" required placeholder="github-pat"></div>
    <div class="col-md-3"><label class="form-label small" for="paths">GitHub paths (optional)</label>
      <input class="form-control form-control-sm" id="paths" name="paths" placeholder="README.md, docs/, adr/"></div>
    <div class="col-md-2"><label class="form-label small" for="schedule2">Schedule</label>
      <input class="form-control form-control-sm" id="schedule2" name="schedule" value="manual"></div>
    <div class="col-md-2"><button class="btn btn-sm btn-primary w-100" type="submit">Create (paused)</button></div>
  </form>
</div></div>"""
        body = (
            '<h1 class="h3 mb-1 text-gray-800">Connectors</h1>'
            f'<p class="text-muted small">Sources that feed drafts into a space. At most {pipeline.max_jobs()} run at once. '
            "Secrets are rejected, personal data is redacted, no raw text is kept.</p>"
            '<div class="card shadow mb-4"><div class="card-body"><div class="table-responsive">'
            '<table class="table table-sm align-middle mb-0"><thead><tr><th>Name</th><th>Kind</th><th>Space</th>'
            "<th>Status</th><th>Schedule</th><th>Last sync (UTC)</th><th>Items</th></tr></thead>"
            f"<tbody>{''.join(rows) or '<tr><td colspan=7 class=text-muted>No connectors configured.</td></tr>'}</tbody>"
            "</table></div></div></div>" + form
        )
        return HTMLResponse(_base("Connectors", body, user=user, message=request.query_params.get("message", ""),
                                  error=request.query_params.get("error", "")))

    async def admin_connectors_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        kind = str(form.get("kind", "folder") or "folder")
        if kind == "github":
            config = {"repo": str(form.get("source", "")).strip(), "paths": str(form.get("paths", "") or "")}
        elif kind == "gdrive":
            config = {"folder_id": str(form.get("source", "")).strip()}
        elif kind == "gmail":
            config = {"label": str(form.get("source", "") or "CentralBrain").strip()}
        else:
            kind = "folder"
            config = {"path": str(form.get("path", "")), "include": str(form.get("include", "") or "")}
        try:
            c = db.create_connector(
                name=str(form.get("name", "")), kind=kind, project=str(form.get("project", "")),
                config=config, secret_ref=str(form.get("secret_ref", "") or ""),
                schedule=str(form.get("schedule", "manual") or "manual"),
                rate_per_min=int(str(form.get("rate_per_min", "60") or 60)),
                max_items=int(str(form.get("max_items", "200") or 200)), actor=user,
            )
        except (ValidationError, ValueError) as exc:
            return _back("/admin/connectors", error=str(exc))
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back(f"/connectors/{c['id']}", message="Connector created (paused)")

    def _load(request: Request, user: User):
        c = db.get_connector(int(request.path_params["connector_id"]))
        if c is None or not db.can_operate_connector(user, c):
            return None
        return c

    async def connectors_show(request: Request) -> Response:
        user = _require_user(request)
        c = _load(request, user)
        if c is None:
            return HTMLResponse(_base("Not found", '<div class="alert alert-warning">Connector not found.</div>', user=user),
                                status_code=404)
        runs = "".join(
            f'<tr><td>#{r["id"]}</td><td>{_esc(r["status"])}</td><td>{_esc(r["trigger"])}</td>'
            f'<td class="small">{_esc(r["started_at"][:16].replace("T", " "))}</td>'
            f'<td class="small">{_esc(_counts(r["counts"]))}{" · " + _esc(r["error"][:120]) if r["error"] else ""}</td></tr>'
            for r in db.list_connector_runs(c["id"])
        )
        items = "".join(
            f'<tr><td class="small">{_esc(i["title"])} <span class="text-muted">#{i["chunk_index"] + 1}</span></td>'
            f'<td>{_esc(i["status"])}{" ⚠" if i["untrusted"] else ""}</td><td class="small">{_esc(i["reject_reason"])}</td>'
            f'<td class="small">{_esc(", ".join(f"{k} {v}" for k, v in (i["pii_counts"] or {}).items()))}</td>'
            f'<td>{f"<a href=/memories/drafts/{i["draft_id"]}>draft #{i["draft_id"]}</a>" if i["draft_id"] else ""}'
            f'{f" <a href=/memories/{i["memory_id"]}>memory #{i["memory_id"]}</a>" if i["memory_id"] else ""}</td></tr>'
            for i in db.list_connector_items(c["id"])
        )
        toggle = ("pause", "Pause") if c["status"] == "active" else ("resume", "Resume")
        actions = (
            f'<form method="post" action="/connectors/{c["id"]}/sync" class="d-inline"><button class="btn btn-sm btn-primary">Sync now</button></form> '
            f'<form method="post" action="/connectors/{c["id"]}/{toggle[0]}" class="d-inline"><button class="btn btn-sm btn-outline-secondary">{toggle[1]}</button></form> '
        )
        if user.is_org_admin:
            actions += (f'<form method="post" action="/connectors/{c["id"]}/delete" class="d-inline" '
                        "onsubmit=\"return confirm('Delete this connector? Drafts and memories it made are kept.');\">"
                        '<button class="btn btn-sm btn-outline-danger">Delete</button></form>')
        cfg = c["config"] or {}
        secret_note = ""
        if c.get("secret_ref"):
            from central_brain.capabilities.connectors.base import secrets_dir

            present = (secrets_dir() / c["secret_ref"]).is_file()
            secret_note = (f' · secret file <code>{_esc(c["secret_ref"])}</code> '
                           + ("present" if present else '<span class="text-danger">missing</span>'))
        source = cfg.get("path") or cfg.get("repo") or cfg.get("folder_id") or cfg.get("label") or ""
        body = f"""
<h1 class="h3 mb-1 text-gray-800">{_esc(c['name'])}</h1>
<p class="small text-muted">{_esc(c['kind'])} → <strong>{_esc(c['project'])}</strong> · source <code>{_esc(source)}</code>{secret_note}
 · {_esc(c['status'])} · schedule {_esc(c['schedule'])} · {_esc(c['rate_per_min'])} chunks/min · {_esc(c['max_items'])} files/run
 · failures in a row {_esc(c['consecutive_failures'])}</p>
<div class="mb-3">{actions}</div>
<div class="card shadow mb-4"><div class="card-body"><h2 class="h6">Runs</h2>
<table class="table table-sm mb-0"><thead><tr><th>Run</th><th>Status</th><th>Trigger</th><th>Started (UTC)</th><th>Counts</th></tr></thead>
<tbody>{runs or '<tr><td colspan=5 class=text-muted>No runs yet.</td></tr>'}</tbody></table></div></div>
<div class="card shadow mb-4"><div class="card-body"><h2 class="h6">Items (latest 100; no content is stored here)</h2>
<table class="table table-sm mb-0"><thead><tr><th>File</th><th>Status</th><th>Reason</th><th>Redacted</th><th>Result</th></tr></thead>
<tbody>{items or '<tr><td colspan=5 class=text-muted>No items yet.</td></tr>'}</tbody></table></div></div>"""
        return HTMLResponse(_base(c["name"], body, user=user, message=request.query_params.get("message", ""),
                                  error=request.query_params.get("error", "")))

    async def connectors_sync(request: Request) -> Response:
        user = _require_user(request)
        c = _load(request, user)
        if c is None:
            return _forbidden(user, "Connector not found or not yours.")
        if pipeline.active_jobs() >= pipeline.max_jobs():
            return _back(f"/connectors/{c['id']}", error=f"{pipeline.max_jobs()} connector jobs are already running; try again shortly")
        pipeline.start_in_background(db, int(c["id"]), trigger="manual", user_id=user.id)
        return _back(f"/connectors/{c['id']}", message="Sync started; refresh to see the run")

    async def _status(request: Request, status: str) -> Response:
        user = _require_user(request)
        try:
            db.set_connector_status(int(request.path_params["connector_id"]), status, actor=user)
        except KeyError:
            return _back("/admin/connectors", error="Connector not found")
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back(f"/connectors/{request.path_params['connector_id']}",
                     message="Connector resumed" if status == "active" else "Connector paused")

    async def connectors_pause(request: Request) -> Response:
        return await _status(request, "paused")

    async def connectors_resume(request: Request) -> Response:
        return await _status(request, "active")

    async def connectors_delete(request: Request) -> Response:
        user = _require_user(request)
        try:
            db.delete_connector(int(request.path_params["connector_id"]), actor=user)
        except KeyError:
            return _back("/admin/connectors", error="Connector not found")
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back("/admin/connectors", message="Connector deleted")

    return [
        Route("/admin/connectors", admin_connectors_get, methods=["GET"]),
        Route("/admin/connectors", admin_connectors_post, methods=["POST"]),
        Route("/connectors/{connector_id:int}", connectors_show, methods=["GET"]),
        Route("/connectors/{connector_id:int}/sync", connectors_sync, methods=["POST"]),
        Route("/connectors/{connector_id:int}/pause", connectors_pause, methods=["POST"]),
        Route("/connectors/{connector_id:int}/resume", connectors_resume, methods=["POST"]),
        Route("/connectors/{connector_id:int}/delete", connectors_delete, methods=["POST"]),
    ]
