"""Wave B 4.1.0 MCP tools: decisions_search, decisions_get, decisions_save."""

from __future__ import annotations

from typing import Any

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def decisions_search(
    q: str = "",
    project: str = "",
    status: str = "",
    limit: int = 50,
) -> str:
    """Search the decision log in spaces you may read."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rows = get_db().list_decisions(
            user, q=q, project=project, status=status, limit=limit
        )
        return _ok({"count": len(rows), "decisions": rows})
    except (ValidationError, ForbiddenError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def decisions_get(decision_id: int) -> str:
    """Return one decision you are allowed to see, including readable citations."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().get_decision(int(decision_id), user=user))
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def decisions_save(
    project: str,
    title: str,
    decision_id: int = 0,
    decided_on: str = "",
    rationale: str = "",
    decided_by: int = 0,
    status: str = "proposed",
    supersedes_id: int = 0,
    citations: list[dict[str, Any]] | None = None,
) -> str:
    """Create or update a decision in a space you may write. Citations are optional."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rec = get_db().save_decision(
            user,
            decision_id=decision_id or None,
            project=project,
            title=title,
            decided_on=decided_on or None,
            rationale=rationale,
            decided_by=decided_by or None,
            status=status,
            supersedes_id=supersedes_id or None,
            citations=citations,
        )
        return _ok(rec)
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))
