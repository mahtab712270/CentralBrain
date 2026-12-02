"""Phase 11.2 Bots UI.

* ``/admin/bots``                 – org admins see every bot; a responsible person sees their own.
* ``/admin/bots/new``             – org admins create a bot; its token is shown once.
* ``/admin/bots/{id}/register``   – org admins attach team/responsible person to an existing bot.
* ``/admin/bots/{id}/rotate``     – second token with a 72 h overlap; shown once.
* ``/admin/bots/{id}/quarantine`` / ``/release`` – stop / restore the bot's tokens.
* ``/admin/bots/{id}/limits``     – org admins set per-bot limits and tool allow-list.
"""

from __future__ import annotations

from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.bots import DEFAULT_LIMITS, EXPIRY_WARN_DAYS, ROTATION_OVERLAP_HOURS
from central_brain.db.database import Database
from central_brain.models import ForbiddenError, User, ValidationError
from central_brain.web.ui import NO_STORE_HEADERS, _base, _esc, _require_user


def _forbidden(user: User | None, msg: str) -> Response:
    return HTMLResponse(
        _base("Forbidden", f'<div class="alert alert-danger">{_esc(msg)}</div>', user=user), status_code=403
    )


def _back(path: str, *, message: str = "", error: str = "") -> RedirectResponse:
    q = "?message=" + quote(message) if message else ("?error=" + quote(error) if error else "")
    return RedirectResponse(path + q, status_code=303)


def _token_page(user: User, *, title: str, bot_name: str, token: str, note: str) -> Response:
    body = f"""
<div class="card shadow cb-bot-token"><div class="card-body">
  <h1 class="h4 text-gray-800">{_esc(title)}</h1>
  <div class="alert alert-warning">Copy this token now. It is shown <strong>once</strong> and is not stored in plain text.
    {note}</div>
  <div class="p-3 bg-dark text-white rounded token-box mb-3" id="token">{_esc(token)}</div>
  <h2 class="h6">Paste it into the bot</h2>
  <ol class="small">
    <li>Open <strong>{_esc(bot_name)}</strong>'s MCP / connector settings.</li>
    <li>Set the CentralBrain server header <code>Authorization: Bearer &lt;token&gt;</code> (or its token field) to the value above.</li>
    <li>Ask the bot to call <code>whoami</code>; it should answer as <strong>{_esc(bot_name)}</strong>.</li>
  </ol>
  <a href="/admin/bots" class="btn btn-outline-secondary">Back to bots</a>
</div></div>"""
    return HTMLResponse(_base(title, body, user=user), headers=NO_STORE_HEADERS)


def _limits_text(lim: dict) -> str:
    parts = [f"{lim['search_per_min']}/min search", f"{lim['writes_per_hour']}/h writes",
             f"{lim['drafts_per_day']}/day drafts"]
    if lim.get("tools"):
        parts.append(f"tools: {', '.join(lim['tools'])}")
    return " · ".join(parts)


def create_bot_routes(db: Database) -> list[Route]:
    def _humans() -> list[dict]:
        return [u for u in db.list_users() if u["role"] != "service" and u["status"] == "active"]

    def _owner_opts(selected: int | None = None) -> str:
        return "".join(
            f'<option value="{u["id"]}"{" selected" if u["id"] == selected else ""}>{_esc(u["username"])}</option>'
            for u in _humans()
        )

    def _team_opts() -> str:
        return '<option value="">(none)</option>' + "".join(
            f'<option value="{_esc(t["slug"])}">{_esc(t["slug"])} – {_esc(t["name"])}</option>' for t in db.list_teams()
        )

    async def admin_bots_get(request: Request) -> Response:
        user = _require_user(request)
        if user.is_service:
            return _forbidden(user, "Bots use the API.")
        bots = db.list_bots() if user.is_org_admin else db.list_bots(owner_user_id=user.id)
        rows = []
        for b in bots:
            status = b["status"]
            badge = ('<span class="badge text-bg-danger">Quarantined</span>' if status == "quarantined"
                     else '<span class="badge text-bg-success">Active</span>')
            if b["user_status"] != "active":
                badge = '<span class="badge text-bg-secondary">Disabled</span>'
            days = b["days_left"]
            exp = "—" if days is None else (f'<span class="text-danger">{days} d</span>' if b["expiring_soon"] else f"{days} d")
            pending = (f'<br><span class="small text-warning">new token waiting (old one works up to {ROTATION_OVERLAP_HOURS} h)</span>'
                       if b["pending_tokens"] else "")
            actions = [
                f'<form method="post" action="/admin/bots/{b["id"]}/rotate" class="d-inline" '
                f"onsubmit=\"return confirm('Issue a new token? The current one keeps working for {ROTATION_OVERLAP_HOURS} h.');\">"
                '<button class="btn btn-sm btn-outline-primary">New token</button></form>'
            ]
            if status == "quarantined":
                actions.append(f'<form method="post" action="/admin/bots/{b["id"]}/release" class="d-inline">'
                               '<button class="btn btn-sm btn-outline-success">Release</button></form>')
            else:
                actions.append(f'<form method="post" action="/admin/bots/{b["id"]}/quarantine" class="d-inline" '
                               "onsubmit=\"return confirm('Quarantine: its tokens stop and its drafts are hidden. Continue?');\">"
                               '<button class="btn btn-sm btn-outline-danger">Quarantine</button></form>')
            extra = ""
            if user.is_org_admin:
                lim = b["limits"]
                tools = ", ".join(lim.get("tools") or [])
                extra = f"""
<details class="small mt-1"><summary>Limits / registration</summary>
<form method="post" action="/admin/bots/{b['id']}/limits" class="row g-1 mt-1">
  <div class="col-4"><input class="form-control form-control-sm" name="search_per_min" value="{lim['search_per_min']}" title="searches per minute"></div>
  <div class="col-4"><input class="form-control form-control-sm" name="writes_per_hour" value="{lim['writes_per_hour']}" title="writes per hour"></div>
  <div class="col-4"><input class="form-control form-control-sm" name="drafts_per_day" value="{lim['drafts_per_day']}" title="drafts per day"></div>
  <div class="col-9"><input class="form-control form-control-sm" name="tools" value="{_esc(tools)}" placeholder="allowed tools (empty = all)"></div>
  <div class="col-3"><button class="btn btn-sm btn-outline-secondary w-100">Save limits</button></div>
</form>
<form method="post" action="/admin/bots/{b['id']}/register" class="row g-1 mt-1">
  <div class="col-4"><select class="form-select form-select-sm" name="owner_user_id">{_owner_opts(b.get('owner_user_id'))}</select></div>
  <div class="col-4"><select class="form-select form-select-sm" name="team">{_team_opts()}</select></div>
  <div class="col-4"><button class="btn btn-sm btn-outline-secondary w-100">{'Update' if b['registered'] else 'Register'}</button></div>
</form></details>"""
            rows.append(
                f'<tr class="cb-bot-row"><td><strong>{_esc(b["username"])}</strong><br>'
                f'<span class="small text-muted">{_esc(b.get("purpose") or "")}</span></td>'
                f'<td>{_esc(b.get("team") or "—")}</td><td>{_esc(b.get("owner_username") or "—")}</td>'
                f"<td>{badge}</td><td>{exp}{pending}</td>"
                f'<td class="small">{_esc((b.get("token_last_used_at") or "never")[:16].replace("T", " "))}</td>'
                f'<td class="small">{_esc(b["pending_drafts"])} drafts · {_esc(b["writes_24h"])} saves/24h<br>'
                f'{_esc(_limits_text(b["limits"]))}</td>'
                f'<td>{" ".join(actions)}{extra}</td></tr>'
            )
        new_btn = ('<a class="btn btn-sm btn-primary mb-3" href="/admin/bots/new">New bot</a>'
                   if user.is_org_admin else "")
        expiring = sum(1 for b in bots if b["expiring_soon"])
        try:
            from central_brain.runtime.metrics import set_gauge

            set_gauge("centralbrain_bot_tokens_expiring", float(db.bot_tokens_expiring()))
        except Exception:  # noqa: BLE001 - metrics are best effort
            pass
        warn = (f'<div class="alert alert-warning small">{expiring} bot token(s) expire within {EXPIRY_WARN_DAYS} days. '
                "Use <em>New token</em>, paste it into the bot, and the old one stops on first use.</div>"
                if expiring else "")
        body = (
            '<h1 class="h3 mb-1 text-gray-800">Bots</h1>'
            '<p class="text-muted small">Each bot has its own token, a team, a responsible person and a private space. '
            "Bot writes to client and shared spaces become drafts that a person confirms.</p>"
            + warn + new_btn
            + '<div class="card shadow mb-4"><div class="card-body"><div class="table-responsive">'
            '<table class="table table-sm align-middle mb-0"><thead><tr><th>Bot</th><th>Team</th><th>Responsible</th>'
            "<th>Status</th><th>Token expires</th><th>Last used (UTC)</th><th>Activity</th><th></th></tr></thead>"
            f"<tbody>{''.join(rows) or '<tr><td colspan=8 class=text-muted>No bots yet.</td></tr>'}</tbody></table>"
            "</div></div></div>"
        )
        return HTMLResponse(_base("Bots", body, user=user, message=request.query_params.get("message", ""),
                                  error=request.query_params.get("error", "")))

    async def admin_bots_new_get(request: Request) -> Response:
        user = _require_user(request)
        d = DEFAULT_LIMITS
        body = f"""
<h1 class="h3 mb-3 text-gray-800">New bot</h1>
<div class="card shadow mb-4"><div class="card-body">
<form method="post" action="/admin/bots/new" class="row g-3">
  <div class="col-md-4"><label class="form-label" for="username">Username</label>
    <input class="form-control" id="username" name="username" required placeholder="father-bot"></div>
  <div class="col-md-4"><label class="form-label" for="display_name">Display name</label>
    <input class="form-control" id="display_name" name="display_name"></div>
  <div class="col-md-4"><label class="form-label" for="platform">Platform</label>
    <input class="form-control" id="platform" name="platform" value="grok"></div>
  <div class="col-md-4"><label class="form-label" for="team">Team</label>
    <select class="form-select" id="team" name="team">{_team_opts()}</select></div>
  <div class="col-md-4"><label class="form-label" for="owner_user_id">Responsible person</label>
    <select class="form-select" id="owner_user_id" name="owner_user_id">{_owner_opts(user.id)}</select></div>
  <div class="col-md-4"><label class="form-label" for="default_project">Default project</label>
    <input class="form-control" id="default_project" name="default_project" placeholder="Acme"></div>
  <div class="col-12"><label class="form-label" for="purpose">Purpose</label>
    <input class="form-control" id="purpose" name="purpose" maxlength="500"></div>
  <div class="col-md-3"><label class="form-label small">Searches / min</label>
    <input class="form-control form-control-sm" name="search_per_min" value="{d['search_per_min']}"></div>
  <div class="col-md-3"><label class="form-label small">Writes / hour</label>
    <input class="form-control form-control-sm" name="writes_per_hour" value="{d['writes_per_hour']}"></div>
  <div class="col-md-3"><label class="form-label small">Drafts / day</label>
    <input class="form-control form-control-sm" name="drafts_per_day" value="{d['drafts_per_day']}"></div>
  <div class="col-12 small text-muted">The bot starts with no client projects. It gets its team's spaces and its own
    private space <code>bot-&lt;username&gt;</code>. Give it client projects (e.g. Acme) in Memberships.</div>
  <div class="col-12"><button class="btn btn-primary" type="submit">Create bot and show token</button></div>
</form></div></div>"""
        return HTMLResponse(_base("New bot", body, user=user, error=request.query_params.get("error", "")))

    def _limits_from(form) -> dict:
        out = {k: str(form.get(k, "") or v) for k, v in DEFAULT_LIMITS.items()}
        tools = str(form.get("tools", "") or "").strip()
        if tools:
            out["tools"] = tools  # type: ignore[assignment]
        return out

    async def admin_bots_new_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            bot, token, space = db.create_bot(
                str(form.get("username", "")),
                owner_user_id=int(str(form.get("owner_user_id", "0") or 0)),
                team=str(form.get("team", "") or ""),
                display_name=str(form.get("display_name", "") or ""),
                purpose=str(form.get("purpose", "") or ""),
                platform=str(form.get("platform", "grok") or "grok"),
                default_project=str(form.get("default_project", "") or ""),
                limits=_limits_from(form),
                actor=user,
            )
        except (ValidationError, ValueError, KeyError) as exc:
            return _back("/admin/bots/new", error=str(exc))
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _token_page(user, title=f"Bot {bot.username} created", bot_name=bot.username, token=token,
                           note=f"Private space <code>{_esc(space)}</code> is ready.")

    def _bot_id(request: Request) -> int:
        return int(request.path_params["bot_id"])

    async def admin_bots_rotate(request: Request) -> Response:
        user = _require_user(request)
        bot_id = _bot_id(request)
        bot = db.get_user_by_id(bot_id)
        if bot is None or not bot.is_service:
            return _back("/admin/bots", error="Bot not found")
        if not db.can_manage_bot(user, bot_id):
            return _forbidden(user, "Only admins or this bot's responsible person.")
        token = db.rotate_with_overlap(bot_id, actor=user)
        return _token_page(user, title=f"New token for {bot.username}", bot_name=bot.username, token=token,
                           note=f"The current token keeps working until the bot first uses this one, "
                                f"or for at most {ROTATION_OVERLAP_HOURS} hours.")

    async def admin_bots_quarantine(request: Request) -> Response:
        return await _set_status(request, "quarantined")

    async def admin_bots_release(request: Request) -> Response:
        return await _set_status(request, "active")

    async def _set_status(request: Request, status: str) -> Response:
        user = _require_user(request)
        try:
            db.set_bot_status(_bot_id(request), status, actor=user)
        except KeyError:
            return _back("/admin/bots", error="Bot not found")
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back("/admin/bots", message="Bot quarantined" if status == "quarantined" else "Bot released")

    async def admin_bots_limits(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            db.set_bot_limits(_bot_id(request), _limits_from(form), actor=user)
        except KeyError:
            return _back("/admin/bots", error="Bot not found")
        except ValidationError as exc:
            return _back("/admin/bots", error=str(exc))
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back("/admin/bots", message="Limits saved")

    async def admin_bots_register(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            db.register_existing_bot(
                _bot_id(request), owner_user_id=int(str(form.get("owner_user_id", "0") or 0)),
                team=str(form.get("team", "") or ""), actor=user,
            )
        except KeyError:
            return _back("/admin/bots", error="Bot not found")
        except (ValidationError, ValueError) as exc:
            return _back("/admin/bots", error=str(exc))
        except ForbiddenError as exc:
            return _forbidden(user, str(exc))
        return _back("/admin/bots", message="Bot registered")

    return [
        Route("/admin/bots", admin_bots_get, methods=["GET"]),
        Route("/admin/bots/new", admin_bots_new_get, methods=["GET"]),
        Route("/admin/bots/new", admin_bots_new_post, methods=["POST"]),
        Route("/admin/bots/{bot_id:int}/rotate", admin_bots_rotate, methods=["POST"]),
        Route("/admin/bots/{bot_id:int}/quarantine", admin_bots_quarantine, methods=["POST"]),
        Route("/admin/bots/{bot_id:int}/release", admin_bots_release, methods=["POST"]),
        Route("/admin/bots/{bot_id:int}/limits", admin_bots_limits, methods=["POST"]),
        Route("/admin/bots/{bot_id:int}/register", admin_bots_register, methods=["POST"]),
    ]
