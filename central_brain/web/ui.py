"""Bootstrap 5 HTML UI (SB Admin 2–style) and JSON API for CentralBrain."""

from __future__ import annotations

import html
import json
import re
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.models import (
    ForbiddenError,
    User,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# Ephemeral last-ingest summary for Conversation UI (no transcript storage).
_LAST_INGEST: dict[str, Any] = {}
# Pages that show a token once must never be cached by a browser or proxy.
NO_STORE_HEADERS = {"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"}
_UI_PATH: ContextVar[str] = ContextVar("centralbrain_ui_path", default="")


def _static_v() -> str:
    """Cache-bust query for /static assets (Cloudflare caches aggressively)."""
    try:
        return str(int((STATIC_DIR / "css" / "sb-admin-2.css").stat().st_mtime))
    except OSError:
        return "1"


def _cookie_secure() -> bool:
    """True when CENTRALBRAIN_COOKIE_SECURE is truthy."""
    from central_brain.settings import load_settings

    return load_settings().cookie_secure_enabled


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _json_for_script(obj: Any) -> str:
    """JSON safe to embed inside a <script> tag (escape <)."""
    return json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")


def _pct_bar(label: str, value: float, *, max_value: float = 1.0) -> str:
    """Bootstrap progress bar for 0..max_value scores."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 0.0
    denom = max_value if max_value else 1.0
    pct = max(0.0, min(100.0, (v / denom) * 100.0))
    return (
        f'<div class="mb-2">'
        f'<div class="d-flex justify-content-between small">'
        f"<span>{_esc(label)}</span><span>{_esc(round(v, 3))}</span></div>"
        f'<div class="progress" style="height:0.5rem">'
        f'<div class="progress-bar" role="progressbar" style="width:{pct:.1f}%" '
        f'aria-valuenow="{pct:.1f}" aria-valuemin="0" aria-valuemax="100"></div>'
        f"</div></div>"
    )


_GATE_RE = re.compile(
    r"<!--cb:if ([a-z_.]+)-->(.*?)(?:<!--cb:else-->(.*?))?<!--cb:endif-->",
    re.DOTALL,
)


def apply_gates(text: str, gates: dict[str, bool] | None) -> str:
    """Keep or drop ``<!--cb:if perm-->…<!--cb:else-->…<!--cb:endif-->`` blocks.

    With ``gates=None`` every guarded block is kept (pre-Phase 10 behaviour);
    an unknown permission name is treated as allowed. UI only — the server
    still checks every request.
    """

    def repl(m: re.Match[str]) -> str:
        allowed = True if gates is None else gates.get(m.group(1), True)
        return m.group(2) if allowed else (m.group(3) or "")

    return _GATE_RE.sub(repl, text)


def _render(name: str, gates: dict[str, bool] | None = None, **ctx: Any) -> str:
    text = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
    text = apply_gates(text, gates)
    for key, value in ctx.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def _caps(user: User) -> Any:
    from central_brain.web.caps import caps_for

    return caps_for(user)


def _disabled_btn(label: str, reason: str, css: str = "btn-outline-secondary") -> str:
    """A visibly disabled action with the reason as a tooltip."""
    return (
        f'<span class="d-inline-block" tabindex="0" title="{_esc(reason)}">'
        f'<button type="button" class="btn btn-sm {css}" disabled aria-disabled="true">'
        f'<i class="fas fa-lock me-1" aria-hidden="true"></i>{_esc(label)}</button></span>'
    )


def _nav_active(path: str, *matches: str) -> str:
    """Return ' active' when path matches any prefix (longest-friendly callers)."""
    if not path:
        return ""
    for m in matches:
        if path == m or path.startswith(m.rstrip("/") + "/"):
            return " active"
        if path == m.rstrip("/"):
            return " active"
    return ""


def _sidebar(user: User | None, path: str = "") -> str:
    if user is None:
        return ""

    # Prefer specific memory sub-routes over generic /memories
    if path.startswith("/memories/new"):
        mem_new, mem_analyze, mem_drafts, mem_conv, mem_list = (
            " active",
            "",
            "",
            "",
            "",
        )
    elif path.startswith("/memories/analyze"):
        mem_new, mem_analyze, mem_drafts, mem_conv, mem_list = (
            "",
            " active",
            "",
            "",
            "",
        )
    elif path.startswith("/memories/drafts"):
        mem_new, mem_analyze, mem_drafts, mem_conv, mem_list = (
            "",
            "",
            " active",
            "",
            "",
        )
    elif path.startswith("/memories/conversation"):
        mem_new, mem_analyze, mem_drafts, mem_conv, mem_list = (
            "",
            "",
            "",
            " active",
            "",
        )
    elif path.startswith("/memories") or path in ("/", "/new") or path.startswith(
        "/memory/"
    ):
        mem_new, mem_analyze, mem_drafts, mem_conv, mem_list = (
            "",
            "",
            "",
            "",
            " active",
        )
    else:
        mem_new = mem_analyze = mem_drafts = mem_conv = mem_list = ""

    from urllib.parse import quote as _q

    from central_brain.rbac import P

    caps = _caps(user)
    can_write = caps.can(P.MEMORY_WRITE)

    if can_write:
        create_block = f"""
  <hr class="sidebar-divider">
  <div class="sidebar-heading">Create / review</div>
  <li class="nav-item{mem_new}">
    <a class="nav-link" href="/memories/new"><i class="fas fa-fw fa-plus"></i><span>New</span></a>
  </li>
  <li class="nav-item{mem_analyze}">
    <a class="nav-link" href="/memories/analyze"><i class="fas fa-fw fa-magic"></i><span>Analyze</span></a>
  </li>
  <li class="nav-item{mem_drafts}">
    <a class="nav-link" href="/memories/drafts"><i class="fas fa-fw fa-clipboard-list"></i><span>Drafts</span></a>
  </li>
  <li class="nav-item{mem_conv}">
    <a class="nav-link" href="/memories/conversation"><i class="fas fa-fw fa-comments"></i><span>Conversation</span></a>
  </li>
"""
    else:
        # Viewers keep read-only draft review; creating is hidden.
        create_block = f"""
  <hr class="sidebar-divider">
  <div class="sidebar-heading">Review</div>
  <li class="nav-item{mem_drafts}">
    <a class="nav-link" href="/memories/drafts"><i class="fas fa-fw fa-clipboard-list"></i><span>Drafts</span></a>
  </li>
"""

    if not caps.is_org_admin:
        create_block += f"""  <li class="nav-item{_nav_active(path, '/notifications')}">
    <a class="nav-link" href="/notifications"><i class="fas fa-fw fa-bell"></i><span>Notifications</span></a>
  </li>
"""

    project_admin_block = ""
    if not caps.is_org_admin and caps.admin_projects:
        first = _q(caps.admin_projects[0])
        project_admin_block = f"""
  <hr class="sidebar-divider">
  <div class="sidebar-heading">Project admin</div>
  <li class="nav-item{_nav_active(path, '/my/projects')}">
    <a class="nav-link" href="/my/projects"><i class="fas fa-fw fa-user-shield"></i><span>My projects</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/audit')}">
    <a class="nav-link" href="/audit?project={first}"><i class="fas fa-fw fa-clipboard-list"></i><span>Project audit</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/search-stats')}">
    <a class="nav-link" href="/admin/search-stats?project={first}"><i class="fas fa-fw fa-chart-bar"></i><span>Project stats</span></a>
  </li>
"""

    admin_block = ""
    if caps.is_org_admin:
        admin_block = f"""
  <hr class="sidebar-divider">
  <div class="sidebar-heading">Admin</div>
  <li class="nav-item{_nav_active(path, '/users')}">
    <a class="nav-link" href="/users"><i class="fas fa-fw fa-users-cog"></i><span>Users</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/tokens')}">
    <a class="nav-link" href="/admin/tokens"><i class="fas fa-fw fa-key"></i><span>Tokens</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/memberships')}">
    <a class="nav-link" href="/admin/memberships"><i class="fas fa-fw fa-th"></i><span>Memberships</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/teams')}">
    <a class="nav-link" href="/admin/teams"><i class="fas fa-fw fa-users"></i><span>Teams</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/bots')}">
    <a class="nav-link" href="/admin/bots"><i class="fas fa-fw fa-robot"></i><span>Bots</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/connectors')}">
    <a class="nav-link" href="/admin/connectors"><i class="fas fa-fw fa-plug"></i><span>Connectors</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/ask')}">
    <a class="nav-link" href="/ask"><i class="fas fa-fw fa-question-circle"></i><span>Ask</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/clients')}">
    <a class="nav-link" href="/clients"><i class="fas fa-fw fa-briefcase"></i><span>Clients</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/people')}">
    <a class="nav-link" href="/people"><i class="fas fa-fw fa-address-book"></i><span>People</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/decisions')}">
    <a class="nav-link" href="/decisions"><i class="fas fa-fw fa-gavel"></i><span>Decisions</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/meetings')}">
    <a class="nav-link" href="/meetings"><i class="fas fa-fw fa-comments"></i><span>Meetings</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/playbooks')}">
    <a class="nav-link" href="/playbooks"><i class="fas fa-fw fa-list-ol"></i><span>Playbooks</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/notifications')}">
    <a class="nav-link" href="/notifications"><i class="fas fa-fw fa-bell"></i><span>Notifications</span></a>
  </li>
<li class="nav-item{_nav_active(path, '/code')}">
    <a class="nav-link" href="/code"><i class="fas fa-fw fa-code"></i><span>Code</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/governance')}">
    <a class="nav-link" href="/admin/governance"><i class="fas fa-fw fa-shield-alt"></i><span>Governance</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/roles')}">
    <a class="nav-link" href="/admin/roles"><i class="fas fa-fw fa-user-tag"></i><span>Roles &amp; permissions</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/search-stats')}">
    <a class="nav-link" href="/admin/search-stats"><i class="fas fa-fw fa-chart-bar"></i><span>Search stats</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/admin/analytics')}">
    <a class="nav-link" href="/admin/analytics"><i class="fas fa-fw fa-chart-line"></i><span>Analytics</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/audit')}">
    <a class="nav-link" href="/audit"><i class="fas fa-fw fa-clipboard-list"></i><span>Audit log</span></a>
  </li>
"""
    if caps.is_owner:
        admin_block += """
  <hr class="sidebar-divider">
  <div class="sidebar-heading">Operations</div>
  <li class="nav-item">
    <a class="nav-link" href="/projects#reprocess-card"><i class="fas fa-fw fa-sync-alt"></i><span>Reprocess</span></a>
  </li>
"""

    return f"""
<ul class="navbar-nav bg-gradient-primary sidebar sidebar-dark accordion" id="accordionSidebar">
  <a class="sidebar-brand d-flex align-items-center justify-content-center" href="/memories">
    <div class="sidebar-brand-icon"><i class="fas fa-brain"></i></div>
    <div class="sidebar-brand-text mx-2">CentralBrain</div>
  </a>
  <hr class="sidebar-divider my-0">
  <div class="sidebar-heading">Core</div>
  <li class="nav-item{mem_list}">
    <a class="nav-link" href="/memories"><i class="fas fa-fw fa-database"></i><span>Memories</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/modules')}">
    <a class="nav-link" href="/modules"><i class="fas fa-fw fa-cubes"></i><span>Modules</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/projects')}">
    <a class="nav-link" href="/projects"><i class="fas fa-fw fa-folder"></i><span>Projects</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/search')}">
    <a class="nav-link" href="/search"><i class="fas fa-fw fa-search"></i><span>Search</span></a>
  </li>
  {create_block}
  <hr class="sidebar-divider">
  <div class="sidebar-heading">Intelligence</div>
  <li class="nav-item{_nav_active(path, '/search-engine')}">
    <a class="nav-link" href="/search-engine"><i class="fas fa-fw fa-search-plus"></i><span>Search Engine</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/cognitive')}">
    <a class="nav-link" href="/cognitive"><i class="fas fa-fw fa-project-diagram"></i><span>Cognitive</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/learning')}">
    <a class="nav-link" href="/learning"><i class="fas fa-fw fa-graduation-cap"></i><span>Learning</span></a>
  </li>
  <li class="nav-item{_nav_active(path, '/eval')}">
    <a class="nav-link" href="/eval"><i class="fas fa-fw fa-vial"></i><span>Eval lab</span></a>
  </li>
  {project_admin_block}
  {admin_block}
</ul>
"""


def _topbar(user: User | None) -> str:
    if user is None:
        return ""
    initial = _esc((user.label or user.role or "?")[:1].upper())
    caps = _caps(user)
    mode_badge = ""
    if caps.is_org_admin:
        shadow = caps.mode == "shadow"
        mode_badge = (
            f'<a href="/admin/roles" class="badge rounded-pill me-2 text-decoration-none '
            f'{"text-bg-warning" if shadow else "text-bg-success"} cb-rbac-mode" '
            f'title="RBAC mode: {"shadow (log only)" if shadow else "enforce"}">'
            f'RBAC {_esc(caps.mode)}</a>'
        )
    return f"""
<nav class="topbar mb-4 static-top shadow" role="navigation" aria-label="Top">
  <div class="topbar-left">
    <button id="sidebarToggle" class="btn btn-link rounded-circle sidebar-toggle" type="button" aria-label="Toggle sidebar">
      <i class="fas fa-bars" aria-hidden="true"></i>
    </button>
  </div>
  <div class="topbar-right ms-auto">
    {mode_badge}
    <a class="topbar-user text-gray-600 small text-decoration-none" href="/account" title="My account">{_esc(user.label)}
      <span class="badge rounded-pill text-bg-light border ms-1 cb-role-badge" data-role="{_esc(user.role)}">{_esc(caps.role_label)}</span></a>
    <span class="img-profile" aria-hidden="true">{initial}</span>
    <span class="topbar-divider" aria-hidden="true"></span>
    <a class="btn btn-sm btn-outline-secondary topbar-logout" href="/logout">
      <i class="fas fa-sign-out-alt fa-fw"></i>
      <span>Logout</span>
    </a>
  </div>
</nav>
"""


def _base(
    title: str,
    body: str,
    message: str = "",
    error: str = "",
    user: User | None = None,
    *,
    layout: str = "app",
    path: str = "",
) -> str:
    flash = ""
    if message:
        flash += f'<div class="alert alert-success alert-dismissible fade show" role="alert">{_esc(message)}<button type="button" class="btn-close" data-bs-dismiss="alert" aria-label="Close"></button></div>'
    if error:
        flash += f'<div class="alert alert-danger alert-dismissible fade show" role="alert">{_esc(error)}<button type="button" class="btn-close" data-bs-dismiss="alert" aria-label="Close"></button></div>'

    if layout == "auth":
        return _render(
            "base.html",
            title=_esc(title),
            body_class="bg-auth",
            chrome_open='<div class="auth-wrapper">',
            chrome_close="</div>",
            flash=flash,
            body=body,
            static_v=_static_v(),
        )

    if user is None:
        # Logged-in edge cases that omit user (e.g. forbidden) — no sidebar.
        return _render(
            "base.html",
            title=_esc(title),
            body_class="",
            chrome_open='<div class="container-fluid py-4">',
            chrome_close="</div>",
            flash=flash,
            body=body,
            static_v=_static_v(),
        )

    sidebar = _sidebar(user, path=path or _UI_PATH.get())
    topbar = _topbar(user)
    chrome_open = f"""
<div id="wrapper">
  {sidebar}
  <div id="content-wrapper" class="d-flex flex-column">
    <div id="content">
      {topbar}
      <div class="container-fluid">
"""
    chrome_close = """
      </div>
    </div>
    <footer class="sticky-footer bg-white">
      <div class="container my-auto">
        <div class="copyright text-center my-auto">
          <span>CentralBrain</span>
        </div>
      </div>
    </footer>
  </div>
</div>
<a class="scroll-to-top rounded" href="#page-top"><i class="fas fa-angle-up"></i></a>
"""
    return _render(
        "base.html",
        title=_esc(title),
        body_class="",
        chrome_open=chrome_open,
        chrome_close=chrome_close,
        flash=flash,
        body=body,
        static_v=_static_v(),
    )


def _options(values: list[str] | frozenset[str], selected: str = "") -> str:
    return "".join(
        f'<option value="{_esc(v)}"'
        + (" selected" if v == selected else "")
        + f">{_esc(v)}</option>"
        for v in sorted(values)
    )


def _importance_options(selected: str | int = 3) -> str:
    sel = str(selected)
    return "".join(
        f'<option value="{n}"' + (" selected" if sel == str(n) else "") + f">{n}</option>"
        for n in range(1, 6)
    )


def _project_names(user: User, db: Database) -> list[str]:
    """Project names the user may select (all for super_admin, assigned for users)."""
    allowed = db.allowed_projects(user)
    if allowed is not None:
        return sorted(allowed)
    return [str(p["name"]) for p in db.list_projects(user)]


def _project_field(
    user: User,
    db: Database,
    selected: str = "",
    *,
    name: str = "project",
    required: bool = True,
    label: str = "Project",
    allow_empty: bool = False,
    names: list[str] | None = None,
    html_id: str | None = None,
) -> str:
    """Always render a <select> of known projects (never a free-text project name)."""
    options = names if names is not None else _project_names(user, db)
    req = " required" if required and not allow_empty else ""
    fid = html_id or name
    if not options:
        return (
            f'<label class="form-label">{_esc(label)}</label>'
            '<div class="alert alert-warning mb-0">'
            "No projects available. Create one under Projects first."
            "</div>"
        )
    empty = ""
    if allow_empty:
        empty = '<option value="">(all)</option>'
    default = selected if selected in options else ("" if allow_empty else options[0])
    opts = empty + _options(options, default)
    return (
        f'<label for="{_esc(fid)}" class="form-label">{_esc(label)}</label>'
        f'<select id="{_esc(fid)}" name="{_esc(name)}" class="form-select"{req}>{opts}</select>'
    )


def _write_project_field(user: User, db: Database, selected: str = "", **kw: Any) -> str:
    """Project select limited to projects where the user is Editor or above."""
    caps = _caps(user)
    names = caps.write_projects
    if not names:
        label = kw.get("label", "Project")
        why = (
            "You are a Viewer on all your projects. Ask a project admin for Editor access."
            if caps.scopes
            else "You are not a member of any project yet."
        )
        return (
            f'<label class="form-label">{_esc(label)}</label>'
            f'<div class="alert alert-warning mb-0 cb-no-write">{_esc(why)}</div>'
        )
    return _project_field(user, db, selected, names=names, **kw)


def _project_multiselect(
    user: User,
    db: Database,
    *,
    name: str = "projects",
    label: str = "Projects",
    selected: list[str] | None = None,
) -> str:
    """Multi-select dropdown for assigning multiple projects (e.g. create user)."""
    options = _project_names(user, db)
    selected_set = set(selected or [])
    if not options:
        return (
            f'<div class="mb-3"><label class="form-label">{_esc(label)}</label>'
            '<div class="alert alert-warning mb-0">No projects available yet.</div></div>'
        )
    opts = "".join(
        f'<option value="{_esc(v)}"'
        + (" selected" if v in selected_set else "")
        + f">{_esc(v)}</option>"
        for v in options
    )
    return (
        f'<div class="mb-3"><label for="{_esc(name)}" class="form-label">{_esc(label)}</label>'
        f'<select id="{_esc(name)}" name="{_esc(name)}" class="form-select" multiple size="{min(8, max(3, len(options)))}">'
        f"{opts}</select>"
        '<div class="form-text">Hold Ctrl/Cmd to select multiple.</div></div>'
    )


def _memory_table(memories: list, caps: Any = None) -> str:
    from central_brain.web.ui_claims import why_html

    if not memories:
        return '<div class="alert alert-secondary">No memories.</div>'
    parts = [
        '<div class="table-responsive"><table class="table table-striped table-hover align-middle">'
        "<thead><tr>"
        "<th>ID</th><th>Project</th><th>Category</th><th>Imp</th>"
        "<th>Content</th><th>Status</th><th>Embed</th><th></th>"
        "</tr></thead><tbody>"
    ]
    for m in memories:
        d = m.to_dict() if hasattr(m, "to_dict") else m
        emb = d.get("embedding_status") or "—"
        emb_badge = {
            "ready": "text-bg-success",
            "failed": "text-bg-danger",
            "pending": "text-bg-warning",
        }.get(emb, "text-bg-secondary")
        parts.append(
            "<tr>"
            f"<td>{_esc(d['id'])}</td>"
            f"<td>{_esc(d['project'])}</td>"
            f"<td>{_esc(d['category'])}</td>"
            f"<td>{_esc(d['importance'])}</td>"
            f"<td><div class=\"content-preview\">{_esc(d['content'][:160])}</div>{why_html(m)}</td>"
            f"<td><span class=\"badge text-bg-secondary\">{_esc(d['status'])}</span></td>"
            f"<td><span class=\"badge {emb_badge}\">{_esc(emb)}</span></td>"
            f'<td class="text-nowrap">'
            f'<a class="btn btn-sm btn-outline-primary" href="/memories/{_esc(d["id"])}" '
            f'target="_blank" rel="noopener noreferrer">View</a> '
            + _edit_link(d["id"], d.get("project"), caps)
            + "</td></tr>"
        )
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _dt_int(qp: Any, key: str, default: int) -> int:
    try:
        return int(qp.get(key, default))
    except (TypeError, ValueError):
        return default


def _edit_link(mid: Any, project: Any, caps: Any) -> str:
    from central_brain.rbac import P

    if caps is not None and not caps.can(P.MEMORY_WRITE, str(project or "")):
        return ""
    return (
        f'<a class="btn btn-sm btn-outline-secondary" href="/memories/{_esc(mid)}/edit">Edit</a>'
    )


def _memory_datatable_row(m: Any, caps: Any = None) -> dict[str, Any]:
    d = m.to_dict() if hasattr(m, "to_dict") else m
    mid = d["id"]
    emb = d.get("embedding_status") or "—"
    emb_badge = {
        "ready": "text-bg-success",
        "failed": "text-bg-danger",
        "pending": "text-bg-warning",
    }.get(emb, "text-bg-secondary")
    content = d.get("content") or ""
    return {
        "id": mid,
        "project": d.get("project") or "",
        "category": d.get("category") or "",
        "importance": d.get("importance"),
        "content": _esc(content[:160]),
        "status": (
            f'<span class="badge text-bg-secondary">{_esc(d.get("status") or "")}</span>'
        ),
        "embedding_status": (
            f'<span class="badge {emb_badge}">{_esc(emb)}</span>'
        ),
        "actions": (
            f'<span class="text-nowrap">'
            f'<a class="btn btn-sm btn-outline-primary" href="/memories/{_esc(mid)}" '
            f'target="_blank" rel="noopener noreferrer">View</a> '
            + _edit_link(mid, d.get("project"), caps)
            + "</span>"
        ),
    }


def _require_user(request: Request) -> User:
    from central_brain.web import caps as _caps_mod

    _UI_PATH.set(request.url.path)
    _caps_mod.reset()
    user = getattr(request.state, "user", None)
    if user is None:
        raise ForbiddenError("Unauthorized")
    return user


def _require_admin(request: Request) -> User:
    """Org admin gate (super_admin or the Phase 8 ``admin`` role).

    In RBAC shadow mode the new ``admin`` role is allowed as well; only
    super_admin-only operations use ``_require_super``.
    """
    user = _require_user(request)
    if not user.is_org_admin:
        raise ForbiddenError("Forbidden: admin only")
    return user


def _require_super(request: Request) -> User:
    user = _require_user(request)
    if not user.is_super_admin:
        raise ForbiddenError("Forbidden: super_admin only")
    return user


def _require_stats(request: Request, db: Database) -> User:
    """Org admins see all stats; a project admin sees stats for that project
    only (``?project=`` is required)."""
    user = _require_user(request)
    if user.is_org_admin:
        return user
    project = (request.query_params.get("project") or "").strip()
    if project and not user.is_service and db.project_scope(user, project) == "admin":
        return user
    raise ForbiddenError("Forbidden: audit.view (org admin, or project admin with ?project=)")


def create_ui_routes(db: Database) -> list[Route]:
    """Assemble UI/API routes. Core handlers live in web.core_routes."""
    from central_brain.web.core_routes import create_core_routes

    return create_core_routes(db)
