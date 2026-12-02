"""Wave B 4.0.0 MCP tools: people_search and people_get."""

from __future__ import annotations

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def people_search(
    q: str = "",
    team: str = "",
    project: str = "",
    status: str = "",
    limit: int = 50,
) -> str:
    """Search the people directory for records you are allowed to see."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rows = get_db().list_people(
            user, q=q, team=team, project=project, status=status, limit=limit
        )
        return _ok({"count": len(rows), "people": rows})
    except ValidationError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def people_get(person_id: int) -> str:
    """Return one person record you are allowed to see, including expertise."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().get_person(int(person_id), user=user))
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))
