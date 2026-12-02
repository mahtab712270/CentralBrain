"""Phase 10 admin and self-service screens.

* ``/account``            – my role, my project roles, my token (rotate once).
* ``/my/projects``        – projects I administer, with audit/stats links.
* ``/admin/tokens``       – token lifecycle for every user: rotate, revoke, expiry.
* ``/admin/memberships``  – cross-project membership grid.
* ``/admin/roles``        – roles, permission matrix and RBAC mode.

Server-side checks stay authoritative: each handler re-checks the role, and
``rbac.ENDPOINT_PERMISSIONS`` gates the route before the handler runs.
Secrets are only ever written into a single ``no-store`` response body and
never logged or put in a URL.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain import rbac
from central_brain.auth import COOKIE_NAME
from central_brain.db.database import Database
from central_brain.models import ForbiddenError, User
from central_brain.web.caps import ROLE_LABELS, caps_for
from central_brain.web.ui import (
    NO_STORE_HEADERS,
    _base,
    _cookie_secure,
    _esc,
    _require_admin,
    _require_user,
)

SCOPE_LABELS = dict(rbac.PROJECT_ROLE_LABELS)
_STATE_BADGE = {
    "active": "text-bg-success",
    "expired": "text-bg-danger",
    "revoked": "text-bg-dark",
    "disabled": "text-bg-secondary",
}
EXPIRY_CHOICES = (7, 30, 90, 180, 365)


def _forbidden(user: User | None, msg: str) -> Response:
    return HTMLResponse(
        _base("Forbidden", f'<div class="alert alert-danger">{_esc(msg)}</div>', user=user),
        status_code=403,
    )


def _page_head(title: str, subtitle: str = "", right: str = "") -> str:
    sub = f'<p class="text-muted small mb-0">{subtitle}</p>' if subtitle else ""
    return (
        '<div class="d-sm-flex align-items-center justify-content-between mb-4">'
        f'<div><h1 class="h3 mb-1 text-gray-800">{title}</h1>{sub}</div>{right}</div>'
    )


def _expiry_text(t: dict[str, Any]) -> str:
    if not t.get("expires_at"):
        return "never"
    days = t.get("days_left")
    if days is None:
        return _esc(t["expires_at"][:10])
    if days <= 0:
        return f'{_esc(t["expires_at"][:10])} <span class="text-danger">(expired)</span>'
    warn = " text-warning" if days <= 14 else ""
    return f'{_esc(t["expires_at"][:10])} <span class="small{warn}">({days} d)</span>'


def create_admin_routes(db: Database) -> list[Route]:
    def _project_ids() -> dict[str, int]:
        return {str(p["name"]): int(p["id"]) for p in db.list_projects(None)}

    # --- self service -------------------------------------------------

    async def account_get(request: Request) -> Response:
        user = _require_user(request)
        caps = caps_for(user, db)
        ids = _project_ids()
        token = next((t for t in db.list_token_status() if t["id"] == user.id), None)
        if user.is_super_admin:
            proj_rows = '<tr><td colspan="3">All projects (Owner)</td></tr>'
        else:
            proj_rows = "".join(
                f"<tr><td><a href=\"/projects/{ids.get(p, 0)}\">{_esc(p)}</a></td>"
                f'<td><span class="badge text-bg-light border">{_esc(SCOPE_LABELS.get(s, s))}</span></td>'
                f"<td class=\"small text-muted\">{_esc(_what_scope_allows(s))}</td></tr>"
                for p, s in sorted(caps.scopes.items(), key=lambda kv: kv[0].lower())
            ) or '<tr><td colspan="3" class="text-muted">No projects yet. Ask an admin.</td></tr>'
        state = token["state"] if token else "active"
        can_rotate = caps.can(rbac.P.TOKEN_SELF)
        rotate_form = (
            '<form method="post" action="/account/token" class="mt-3" '
            "onsubmit=\"return confirm('Rotate your token? The old one stops working now and "
            "you must update Cursor / mcp.json.');\">"
            '<button class="btn btn-warning btn-sm" type="submit">'
            '<i class="fas fa-sync-alt me-1" aria-hidden="true"></i>Rotate my token</button>'
            '<div class="form-text">The new token is shown once. You stay signed in.</div></form>'
            if can_rotate
            else ""
        )
        body = _page_head("My account", "Your role, project access and token.") + f"""
<div class="row">
  <div class="col-lg-5">
    <div class="card shadow mb-4"><div class="card-body">
      <h2 class="h6 text-primary">Identity</h2>
      <dl class="row mb-0 small">
        <dt class="col-5">Username</dt><dd class="col-7">{_esc(user.username)}</dd>
        <dt class="col-5">Name</dt><dd class="col-7">{_esc(user.display_name or "—")}</dd>
        <dt class="col-5">Global role</dt><dd class="col-7"><span class="badge text-bg-primary cb-account-role">{_esc(caps.role_label)}</span></dd>
      </dl>
    </div></div>
    <div class="card shadow mb-4"><div class="card-body">
      <h2 class="h6 text-primary">Token</h2>
      <dl class="row mb-0 small">
        <dt class="col-5">Status</dt><dd class="col-7"><span class="badge {_STATE_BADGE.get(state, "text-bg-secondary")}">{_esc(state)}</span></dd>
        <dt class="col-5">Expires</dt><dd class="col-7">{_expiry_text(token) if token else "never"}</dd>
        <dt class="col-5">Last rotated</dt><dd class="col-7">{_esc((token or {}).get("rotated_at", "")[:19] or "never")}</dd>
      </dl>
      {rotate_form}
    </div></div>
  </div>
  <div class="col-lg-7">
    <div class="card shadow mb-4"><div class="card-body">
      <h2 class="h6 text-primary">My projects</h2>
      <div class="table-responsive"><table class="table table-sm align-middle mb-0">
        <thead><tr><th>Project</th><th>Role</th><th>Can</th></tr></thead>
        <tbody>{proj_rows}</tbody></table></div>
    </div></div>
  </div>
</div>"""
        return HTMLResponse(
            _base(
                "My account",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def account_token_rotate(request: Request) -> Response:
        user = _require_user(request)
        if user.is_service:
            return _forbidden(None, "Bots cannot use the web UI.")
        try:
            token = db.regenerate_token(user.id)
        except (KeyError, ValueError) as exc:
            return RedirectResponse("/account?error=" + quote(str(exc)), status_code=303)
        body = f"""
<div class="card shadow"><div class="card-body">
  <h1 class="h4 text-gray-800">Your new token</h1>
  <div class="alert alert-warning">Copy this token now. It is shown once and is not stored in plain text.
    Your old token no longer works; update Cursor <code>mcp.json</code>.</div>
  <div class="p-3 bg-dark text-white rounded token-box mb-3" id="token">{_esc(token)}</div>
  <a href="/account" class="btn btn-outline-secondary">Back to my account</a>
</div></div>"""
        resp = HTMLResponse(
            _base("Your new token", body, message="Token rotated.", user=user),
            headers=NO_STORE_HEADERS,
        )
        # Keep this browser signed in with the new token.
        resp.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(),
            max_age=60 * 60 * 24 * 30,
        )
        return resp

    async def my_projects_get(request: Request) -> Response:
        user = _require_user(request)
        caps = caps_for(user, db)
        ids = _project_ids()
        names = sorted(caps.scopes) if not user.is_super_admin else sorted(ids)
        rows = []
        for name in sorted(names, key=str.lower):
            scope = caps.scope(name) or ""
            q = quote(name)
            tools = ""
            if scope == "admin":
                tools = (
                    f'<a class="btn btn-sm btn-outline-primary me-1" href="/projects/{ids.get(name, 0)}">Members</a>'
                    f'<a class="btn btn-sm btn-outline-primary me-1" href="/audit?project={q}">Audit</a>'
                    f'<a class="btn btn-sm btn-outline-primary me-1" href="/admin/search-stats?project={q}">Stats</a>'
                )
            tools += f'<a class="btn btn-sm btn-outline-secondary" href="/memories?project={q}">Memories</a>'
            rows.append(
                f"<tr><td><strong>{_esc(name)}</strong></td>"
                f'<td><span class="badge text-bg-light border">{_esc(SCOPE_LABELS.get(scope, scope or "—"))}</span></td>'
                f'<td class="text-nowrap">{tools}</td></tr>'
            )
        body = _page_head(
            "My projects", "Projects you belong to. Project admins manage members and see audit and stats."
        ) + (
            '<div class="card shadow mb-4"><div class="card-body"><div class="table-responsive">'
            '<table class="table table-sm align-middle mb-0"><thead><tr><th>Project</th><th>Your role</th><th></th></tr></thead>'
            f"<tbody>{''.join(rows) or '<tr><td colspan=3 class=text-muted>No projects.</td></tr>'}</tbody></table>"
            "</div></div></div>"
        )
        return HTMLResponse(_base("My projects", body, user=user))

    # --- tokens -------------------------------------------------------

    async def admin_tokens_get(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return _forbidden(None, "Admin only.")
        role_filter = (request.query_params.get("role") or "").strip()
        state_filter = (request.query_params.get("state") or "").strip()
        tokens = db.list_token_status()
        counts: dict[str, int] = {}
        for t in tokens:
            counts[t["state"]] = counts.get(t["state"], 0) + 1
        rows = []
        for t in tokens:
            if role_filter and t["role"] != role_filter:
                continue
            if state_filter and t["state"] != state_filter:
                continue
            manageable = admin.is_super_admin or t["role"] != rbac.ROLE_SUPER_ADMIN
            if manageable:
                is_bot = t["role"] == rbac.ROLE_SERVICE
                opts = "".join(
                    f'<option value="{d}">{d} days</option>'
                    for d in EXPIRY_CHOICES
                    if not is_bot or d <= rbac.SERVICE_TOKEN_TTL_DAYS
                ) + ("" if is_bot else '<option value="never">never</option>')
                uid = _esc(t["id"])
                actions = (
                    f'<form method="post" action="/users/{uid}/regen" class="d-inline" '
                    f"onsubmit=\"return confirm('Rotate the token for {_esc(t['username'])}? "
                    "The old token stops working now.');\">"
                    '<button class="btn btn-sm btn-outline-warning" type="submit">Rotate</button></form> '
                    + (
                        f'<form method="post" action="/users/{uid}/revoke" class="d-inline" '
                        f"onsubmit=\"return confirm('Revoke the token for {_esc(t['username'])}?');\">"
                        '<input type="hidden" name="next" value="/admin/tokens">'
                        '<button class="btn btn-sm btn-outline-danger" type="submit">Revoke</button></form> '
                        if t["state"] != "revoked" and t["id"] != admin.id
                        else ""
                    )
                    + f'<form method="post" action="/users/{uid}/expiry" class="d-inline-flex gap-1 align-items-center">'
                    f'<select name="days" class="form-select form-select-sm" aria-label="Expiry">{opts}</select>'
                    '<button class="btn btn-sm btn-outline-primary" type="submit">Set expiry</button></form>'
                )
            else:
                actions = '<span class="small text-muted">Owner only</span>'
            rows.append(
                "<tr>"
                f'<td><a href="/users/{_esc(t["id"])}">{_esc(t["username"])}</a></td>'
                f"<td>{_esc(ROLE_LABELS.get(t['role'], t['role']))}</td>"
                f'<td><span class="badge {_STATE_BADGE.get(t["state"], "text-bg-secondary")}">{_esc(t["state"])}</span></td>'
                f"<td>{_expiry_text(t)}</td>"
                f"<td class=\"small\">{_esc(t['rotated_at'][:19] or 'never')}</td>"
                f'<td class="text-nowrap">{actions}</td>'
                "</tr>"
            )

        def _opt(values: list[tuple[str, str]], sel: str) -> str:
            return "".join(
                f'<option value="{_esc(v)}"{" selected" if v == sel else ""}>{_esc(lbl)}</option>'
                for v, lbl in values
            )

        summary = " ".join(
            f'<span class="badge {_STATE_BADGE.get(k, "text-bg-secondary")} me-1">{_esc(k)}: {v}</span>'
            for k, v in sorted(counts.items())
        )
        right = (
            '<div><a href="/users/new?role=service" class="btn btn-outline-primary btn-sm me-1">'
            '<i class="fas fa-robot me-1" aria-hidden="true"></i>New bot</a>'
            '<a href="/users/new" class="btn btn-primary btn-sm">'
            '<i class="fas fa-plus me-1" aria-hidden="true"></i>New user + token</a></div>'
        )
        body = _page_head(
            "Tokens",
            "Rotate, revoke or set expiry. A new token is shown once and never stored in plain text. "
            f"Bot tokens always expire (max {rbac.SERVICE_TOKEN_TTL_DAYS} days).",
            right,
        ) + f"""
<div class="card shadow mb-4"><div class="card-body">
  <form method="get" action="/admin/tokens" class="row g-2 align-items-end mb-3">
    <div class="col-md-3"><label class="form-label small" for="role">Role</label>
      <select class="form-select form-select-sm" id="role" name="role">{_opt([("", "(all)")] + [(r, ROLE_LABELS[r]) for r in rbac.GLOBAL_ROLES], role_filter)}</select></div>
    <div class="col-md-3"><label class="form-label small" for="state">State</label>
      <select class="form-select form-select-sm" id="state" name="state">{_opt([("", "(all)"), ("active", "active"), ("expired", "expired"), ("revoked", "revoked"), ("disabled", "disabled")], state_filter)}</select></div>
    <div class="col-md-2"><button class="btn btn-sm btn-outline-primary w-100" type="submit">Filter</button></div>
    <div class="col-md-4 text-md-end">{summary}</div>
  </form>
  <div class="table-responsive"><table class="table table-sm table-striped align-middle mb-0">
    <thead><tr><th>User</th><th>Role</th><th>Token</th><th>Expires</th><th>Last rotated</th><th></th></tr></thead>
    <tbody>{"".join(rows) or '<tr><td colspan="6" class="text-muted">No tokens match.</td></tr>'}</tbody>
  </table></div>
</div></div>"""
        return HTMLResponse(
            _base(
                "Tokens",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=admin,
            )
        )

    async def users_expiry(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return _forbidden(None, "Admin only.")
        user_id = int(request.path_params["user_id"])
        form = await request.form()
        raw = str(form.get("days", "") or "").strip().lower()
        try:
            days = None if raw == "never" else int(raw)
            updated = db.set_token_expiry(user_id, days, actor=admin)
        except ForbiddenError as exc:
            return _forbidden(admin, str(exc))
        except (KeyError, ValueError) as exc:
            return RedirectResponse("/admin/tokens?error=" + quote(str(exc)), status_code=303)
        when = "never expires" if days is None else f"expires in {days} days"
        return RedirectResponse(
            "/admin/tokens?message=" + quote(f"Token for {updated.username} {when}"),
            status_code=303,
        )

    # --- memberships --------------------------------------------------

    async def admin_memberships_get(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return _forbidden(None, "Admin only.")
        projects = db.list_projects(None)
        users = [u for u in db.list_users() if u["status"] == "active"]
        scopes = {u["id"]: db.user_project_scopes(int(u["id"])) for u in users}
        head = "".join(
            f'<th class="text-nowrap"><a href="/projects/{_esc(p["id"])}">{_esc(p["name"])}</a></th>'
            for p in projects
        )
        rows = []
        for u in users:
            role = str(u["role"])
            cells = []
            for p in projects:
                name = str(p["name"])
                if role == rbac.ROLE_SUPER_ADMIN:
                    cells.append('<td class="text-muted small">all</td>')
                    continue
                cur = scopes[u["id"]].get(name, "")
                touchable = role != rbac.ROLE_ADMIN or admin.is_org_admin
                choices = ["read", "write"] + ([] if role == rbac.ROLE_SERVICE else ["admin"])
                opts = '<option value="">—</option>' + "".join(
                    f'<option value="{c}"{" selected" if c == cur else ""}>{SCOPE_LABELS[c]}</option>'
                    for c in choices
                )
                if not touchable:
                    cells.append(f"<td>{_esc(SCOPE_LABELS.get(cur, '—'))}</td>")
                    continue
                pid = _esc(p["id"])
                uname = _esc(u["username"])
                cell = (
                    f'<form method="post" action="/projects/{pid}/assign-user" class="d-flex gap-1 m-0">'
                    f'<input type="hidden" name="username" value="{uname}">'
                    '<input type="hidden" name="next" value="/admin/memberships">'
                    f'<select name="scope" class="form-select form-select-sm cb-member-scope" '
                    f'aria-label="{uname} on {_esc(name)}">{opts}</select>'
                    '<button class="btn btn-sm btn-outline-primary" type="submit" title="Save">'
                    '<i class="fas fa-check" aria-hidden="true"></i></button></form>'
                )
                if cur:
                    cell += (
                        f'<form method="post" action="/projects/{pid}/members/remove" class="m-0 mt-1">'
                        f'<input type="hidden" name="username" value="{uname}">'
                        '<input type="hidden" name="next" value="/admin/memberships">'
                        '<button class="btn btn-link btn-sm p-0 text-danger" type="submit">remove</button></form>'
                    )
                cells.append(f"<td>{cell}</td>")
            rows.append(
                f'<tr><th class="text-nowrap"><a href="/users/{_esc(u["id"])}">{_esc(u["username"])}</a>'
                f'<div class="small text-muted">{_esc(ROLE_LABELS.get(role, role))}</div></th>'
                + "".join(cells)
                + "</tr>"
            )
        body = _page_head(
            "Memberships",
            "Who has which project role. Viewer = read, Editor = write, Project admin = manage members. "
            "Bots are capped at Editor. Org admins have no project data access unless listed here.",
        ) + (
            '<div class="card shadow mb-4"><div class="card-body"><div class="table-responsive">'
            '<table class="table table-sm table-bordered align-middle mb-0 cb-membership-grid">'
            f"<thead><tr><th>User</th>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
            "</div></div></div>"
        )
        return HTMLResponse(
            _base(
                "Memberships",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=admin,
            )
        )

    # --- roles --------------------------------------------------------

    async def admin_roles_get(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return _forbidden(None, "Admin only.")
        users = db.list_users()
        counts = {r: 0 for r in rbac.GLOBAL_ROLES}
        for u in users:
            counts[str(u["role"])] = counts.get(str(u["role"]), 0) + 1
        mode = rbac.mode()
        mode_note = (
            '<div class="alert alert-warning mb-0"><strong>Shadow mode.</strong> Denials are logged '
            "(<code>rbac.would_deny</code> in the audit log) but 2.0 behaviour is still allowed. "
            "The UI already hides actions each role cannot do.</div>"
            if mode == "shadow"
            else '<div class="alert alert-success mb-0"><strong>Enforce mode.</strong> '
            "The matrix below is enforced on every request.</div>"
        )
        would_deny = db.list_audit(project="", username="", action="rbac.would_deny", limit=200)
        role_cards = "".join(
            f'<div class="col-md-3"><div class="card shadow-sm mb-3"><div class="card-body">'
            f'<div class="small text-muted">{_esc(r)}</div>'
            f'<div class="h5 mb-0">{_esc(ROLE_LABELS[r])} <span class="badge text-bg-light border">{counts.get(r, 0)}</span></div>'
            f'<div class="small mt-1">{_esc(_ROLE_SUMMARY[r])}</div></div></div></div>'
            for r in rbac.GLOBAL_ROLES
        )
        matrix_rows = "".join(
            f"<tr><td><code>{_esc(m['permission'])}</code></td>"
            f"<td>{_esc(m['project_role'] or '—')}</td>"
            f"<td>{_esc(', '.join(ROLE_LABELS.get(r, r) for r in m['global_roles']) or '—')}</td></tr>"
            for m in rbac.describe_matrix()
        )
        audit_link = (
            '<a href="/audit?action=rbac." class="btn btn-sm btn-outline-secondary">RBAC audit entries</a>'
        )
        body = _page_head(
            "Roles &amp; permissions",
            f"RBAC mode: <strong>{_esc(mode)}</strong>. Change roles on a user's page.",
            audit_link,
        ) + f"""
<div class="mb-4">{mode_note}</div>
<div class="row">{role_cards}</div>
<div class="row">
  <div class="col-lg-8">
    <div class="card shadow mb-4"><div class="card-body">
      <h2 class="h6 text-primary">Permission matrix</h2>
      <p class="small text-muted">A project permission needs at least that project role on the project.
        A global role grants the permission everywhere. Owner has everything.</p>
      <div class="table-responsive"><table class="table table-sm table-striped align-middle mb-0 cb-matrix">
        <thead><tr><th>Permission</th><th>Min project role</th><th>Global roles</th></tr></thead>
        <tbody>{matrix_rows}</tbody></table></div>
    </div></div>
  </div>
  <div class="col-lg-4">
    <div class="card shadow mb-4"><div class="card-body">
      <h2 class="h6 text-primary">Shadow denials</h2>
      <p class="h3 mb-1">{len(would_deny)}</p>
      <p class="small text-muted mb-0">recent <code>rbac.would_deny</code> entries (last 200 max).
        Review before switching to enforce.</p>
    </div></div>
  </div>
</div>"""
        return HTMLResponse(_base("Roles", body, user=admin))

    return [
        Route("/account", account_get, methods=["GET"]),
        Route("/account/token", account_token_rotate, methods=["POST"]),
        Route("/my/projects", my_projects_get, methods=["GET"]),
        Route("/admin/tokens", admin_tokens_get, methods=["GET"]),
        Route("/users/{user_id:int}/expiry", users_expiry, methods=["POST"]),
        Route("/admin/memberships", admin_memberships_get, methods=["GET"]),
        Route("/admin/roles", admin_roles_get, methods=["GET"]),
    ]


_ROLE_SUMMARY = {
    rbac.ROLE_SUPER_ADMIN: "Everything, including ops, backups and other owners.",
    rbac.ROLE_ADMIN: "Users, tokens, projects, memberships, audit. No project data unless a member.",
    rbac.ROLE_USER: "Works in assigned projects per project role.",
    rbac.ROLE_SERVICE: "API / MCP only, no web UI. At most Editor; token must expire.",
}


def _what_scope_allows(scope: str) -> str:
    return {
        "read": "Read memories, modules, eval",
        "write": "Read + create, edit, verify, run eval",
        "admin": "Everything incl. delete, resolve conflicts, approve learning, manage members",
    }.get(scope, "")
