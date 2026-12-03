"""Wave B 4.3.0 MCP tools: playbooks_search, playbooks_get, playbooks_save."""

from __future__ import annotations

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def playbooks_search(q: str = "", project: str = "", limit: int = 50) -> str:
    """Search SOP playbooks (published ones, or all if you can write the space)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rows = get_db().list_playbooks(user, q=q, project=project, limit=limit)
        return _ok({"count": len(rows), "playbooks": rows})
    except (ValidationError, ForbiddenError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def playbooks_get(playbook_id: int = 0, project: str = "", slug: str = "", version: int = 0) -> str:
    """Return a playbook's steps by id, or by project + slug. Cite it as playbook:<slug>@v<N>."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        db = get_db()
        if playbook_id:
            return _ok(db.get_playbook(int(playbook_id), user=user, version=version or None))
        return _ok(db.get_playbook_by_slug(project, slug, user=user, version=version or None))
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def playbooks_save(
    project: str = "",
    title: str = "",
    body: str = "",
    playbook_id: int = 0,
    slug: str = "",
    summary: str = "",
    publish: bool = False,
) -> str:
    """Create a playbook or add a new version (Markdown steps). Publishing makes it visible to readers."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rec = get_db().save_playbook(
            user, playbook_id=playbook_id or None, project=project, slug=slug, title=title,
            body=body, summary=summary, publish=bool(publish),
        )
        return _ok(rec)
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))
