"""Phase 11.5 Governance UI (admins; a space's Project admin for their space).

* ``/admin/governance``                    – spaces you govern.
* ``/governance/{space}``                  – retention, PII report, access review, export, delete.
* ``/governance/{space}/policy``           – POST retention days.
* ``/governance/{space}/retention``        – POST preview | apply (manual).
* ``/governance/{space}/export``           – JSON download (audited).
* ``/governance/{space}/access.csv``       – access review as CSV.
* ``/governance/{space}/delete``           – POST, admins only, typed confirmation; writes a pre-delete export.
Reports show counts and ids only, never memory content.
"""

from __future__ import annotations

import csv
import io
import json
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.db.governance import POLICY_FIELDS, retention_auto
from central_brain.models import ForbiddenError, User, ValidationError
from central_brain.web.ui import _base, _esc, _require_user


def _forbidden(user: User | None, msg: str) -> Response:
    return HTMLResponse(_base("Forbidden", f'<div class="alert alert-danger">{_esc(msg)}</div>', user=user),
                        status_code=403)


def _back(space: str, *, message: str = "", error: str = "") -> RedirectResponse:
    q = "?message=" + quote(message) if message else ("?error=" + quote(error) if error else "")
    return RedirectResponse(f"/governance/{quote(space)}" + q, status_code=303)


def _kv(d: dict) -> str:
    return ", ".join(f"{_esc(k)} {_esc(v)}" for k, v in sorted(d.items())) or "none"


LABELS = {"pending_draft_days": "Reject pending drafts older than (days)",
          "connector_memory_days": "Expire connector-made memories older than (days)",
          "log_days": "Prune search / AI logs older than (days)"}


def create_governance_routes(db: Database) -> list[Route]:
    def _space(request: Request, user: User) -> str:
        space = request.path_params["space"]
        if not db.can_govern_space(user, space) or db.get_project_by_name(space) is None:
            raise ForbiddenError("You do not govern this space")
        return space

    async def admin_governance_get(request: Request) -> Response:
        user = _require_user(request)
        if user.is_service:
            return _forbidden(user, "Bots use the API.")
        rows = "".join(f'<li class="list-group-item"><a href="/governance/{quote(s)}">{_esc(s)}</a></li>'
                       for s in db.governed_spaces(user))
        body = ('<p class="text-muted small">Retention, PII report, access review and export/delete per space. '
                f'Automatic retention is <strong>{"on" if retention_auto() else "off"}</strong>; delete is never automatic.</p>'
                f'<ul class="list-group mb-4">{rows or "<li class=list-group-item>No spaces you govern.</li>"}</ul>')
        return HTMLResponse(_base("Governance", body, user=user))

    async def governance_show(request: Request) -> Response:
        user = _require_user(request)
        try:
            space = _space(request, user)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        pol = db.get_space_policy(space)
        pii = db.pii_report(space, actor=user)
        acc = db.access_review(space, actor=user)
        fields = "".join(
            f'<div class="col-md-4"><label class="form-label small" for="{f}">{_esc(LABELS[f])}</label>'
            f'<input class="form-control form-control-sm" id="{f}" name="{f}" value="{_esc(pol.get(f) or "")}" '
            'placeholder="keep"></div>' for f in POLICY_FIELDS)
        people = "".join(
            f'<tr><td>{_esc(p["username"])}</td><td>{_esc(p["kind"])}</td><td>{_esc(p["scope"])}</td>'
            f'<td>{_esc(", ".join(p["via"]))}</td><td class="small">{_esc(str(p["last_used"])[:16])}</td>'
            f'<td class="small text-danger">{_esc("; ".join(p["flags"]))}</td></tr>' for p in acc["principals"])
        teams = ", ".join(f'{_esc(t["team"])} ({_esc(t["scope"])}, {t["members"]} members)' for t in acc["teams"]) or "none"
        actions = "".join(
            f'<tr><td class="small">{_esc(str(a["created_at"])[:16])}</td><td>{_esc(a["action"])}</td>'
            f'<td>{_esc(a.get("username") or a["trigger"])}</td><td class="small">{_kv(a["counts"] or {})}</td></tr>'
            for a in db.list_governance_actions(space))
        delete = ""
        if user.is_org_admin:
            prev = db.delete_space_preview(space, actor=user)
            delete = f"""
<div class="card border-danger shadow mb-4"><div class="card-body">
  <h2 class="h6 text-danger">Delete this space's data</h2>
  <p class="small">Permanently deletes: {_kv({k: v for k, v in prev.items() if v})}. The space, its grants and the
  audit log are kept. A full export is written to <code>data/exports/</code> first. This never runs automatically.</p>
  <form method="post" action="/governance/{quote(space)}/delete" class="row g-2 align-items-end">
    <div class="col-md-4"><label class="form-label small" for="confirm">Type the space name to confirm</label>
      <input class="form-control form-control-sm" id="confirm" name="confirm" autocomplete="off" required></div>
    <div class="col-md-5 form-check ms-2"><input class="form-check-input" type="checkbox" id="ack" name="acknowledge" value="yes">
      <label class="form-check-label small" for="ack">I understand this cannot be undone from the app.</label></div>
    <div class="col-md-2"><button class="btn btn-sm btn-danger w-100" type="submit">Delete data</button></div>
  </form></div></div>"""
        body = f"""
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">Retention</h2>
  <p class="small text-muted">Empty = keep forever. Retention never deletes memories (it rejects old pending drafts,
    sets an end date on old connector-made memories and prunes old logs). Automatic retention:
    <strong>{"on" if retention_auto() else "off"}</strong>.</p>
  <form method="post" action="/governance/{quote(space)}/policy" class="row g-2 align-items-end">{fields}
    <div class="col-md-2"><button class="btn btn-sm btn-primary w-100" type="submit">Save</button></div></form>
  <form method="post" action="/governance/{quote(space)}/retention" class="mt-2 d-flex gap-2">
    <button class="btn btn-sm btn-outline-secondary" name="mode" value="preview">Preview</button>
    <button class="btn btn-sm btn-outline-warning" name="mode" value="apply">Apply now</button></form>
</div></div>
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">PII report</h2>
  <ul class="small mb-0">
    <li>Redacted while importing: {_kv(pii["redacted_at_import"])}</li>
    <li>Rejected while importing: {_kv(pii["rejected_at_import"])}; untrusted items {pii["untrusted_items"]}</li>
    <li>Still matching PII patterns: memories {_kv(pii["residual"]["memories"])} (ids {_esc(pii["residual_ids"]["memories"][:30])});
      pending drafts {_kv(pii["residual"]["drafts"])} (ids {_esc(pii["residual_ids"]["drafts"][:30])})</li>
    <li>Secret-like text: memories {_esc(pii["secret_like"]["memories"][:30])}; drafts {_esc(pii["secret_like"]["drafts"][:30])}</li>
    <li>Scanned: {pii["scanned"]["memories"]} active memories, {pii["scanned"]["drafts"]} pending drafts</li>
  </ul></div></div>
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">Access review <a class="small ms-2" href="/governance/{quote(space)}/access.csv">CSV</a></h2>
  <p class="small">Teams: {teams}. Flagged: <strong>{acc["flagged"]}</strong>.</p>
  <div class="table-responsive"><table class="table table-sm mb-0"><thead><tr><th>Who</th><th>Kind</th><th>Scope</th>
  <th>Via</th><th>Last used (UTC)</th><th>Flags</th></tr></thead><tbody>{people}</tbody></table></div>
</div></div>
<div class="card shadow mb-4"><div class="card-body">
  <h2 class="h6">Export</h2><a class="btn btn-sm btn-outline-primary" href="/governance/{quote(space)}/export">Download JSON</a>
  <span class="small text-muted ms-2">Memories, links, versions, drafts, sources, connectors, grants, policy. Audited.</span>
</div></div>
{delete}
<div class="card shadow mb-4"><div class="card-body"><h2 class="h6">History</h2>
  <table class="table table-sm mb-0"><tbody>{actions or '<tr><td class=text-muted>None yet.</td></tr>'}</tbody></table></div></div>"""
        return HTMLResponse(_base(f"Governance · {space}", body, user=user,
                                  message=request.query_params.get("message", ""),
                                  error=request.query_params.get("error", "")))

    async def governance_policy(request: Request) -> Response:
        user = _require_user(request)
        try:
            space = _space(request, user)
            form = await request.form()
            db.set_space_policy(space, actor=user, **{f: str(form.get(f, "") or "") for f in POLICY_FIELDS})
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        except ValidationError as exc:
            return _back(request.path_params["space"], error=str(exc))
        return _back(space, message="Retention saved")

    async def governance_retention(request: Request) -> Response:
        user = _require_user(request)
        try:
            space = _space(request, user)
            form = await request.form()
            apply = str(form.get("mode", "preview")) == "apply"
            counts = db.apply_retention(space, actor=user, dry_run=not apply)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back(space, message=("Applied: " if apply else "Would affect: ") + _kv(counts).replace("&amp;", "&"))

    async def governance_export(request: Request) -> Response:
        user = _require_user(request)
        try:
            space = _space(request, user)
            data = db.export_space(space, actor=user)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in space)
        return Response(json.dumps(data, default=str, indent=1), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="space-{safe}.json"',
                                 "Cache-Control": "no-store"})

    async def governance_access_csv(request: Request) -> Response:
        user = _require_user(request)
        try:
            space = _space(request, user)
            acc = db.access_review(space, actor=user)
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["username", "kind", "role", "scope", "via", "owner", "last_used", "flags"])
        for p in acc["principals"]:
            w.writerow([p["username"], p["kind"], p["role"], p["scope"], ";".join(p["via"]), p["owner"],
                        p["last_used"], ";".join(p["flags"])])
        return Response(buf.getvalue(), media_type="text/csv", headers={"Cache-Control": "no-store"})

    async def governance_delete(request: Request) -> Response:
        user = _require_user(request)
        try:
            space = _space(request, user)
            if not user.is_org_admin:
                raise ForbiddenError("Only admins delete a space's data")
            form = await request.form()
            res = db.delete_space_data(space, actor=user, confirm=str(form.get("confirm", "")),
                                       acknowledge=str(form.get("acknowledge", "")) == "yes")
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        except ValidationError as exc:
            return _back(request.path_params["space"], error=str(exc))
        return _back(space, message=f"Deleted {res['counts'].get('memories', 0)} memories; export {res['export_file']}")

    return [
        Route("/admin/governance", admin_governance_get, methods=["GET"]),
        Route("/governance/{space}", governance_show, methods=["GET"]),
        Route("/governance/{space}/policy", governance_policy, methods=["POST"]),
        Route("/governance/{space}/retention", governance_retention, methods=["POST"]),
        Route("/governance/{space}/export", governance_export, methods=["GET"]),
        Route("/governance/{space}/access.csv", governance_access_csv, methods=["GET"]),
        Route("/governance/{space}/delete", governance_delete, methods=["POST"]),
    ]
