"""Phase 11.6 MCP tools: company_ask (cited answer or "I don't know") and client_record."""

from __future__ import annotations

from central_brain.intelligence.company_qa import company_ask as _ask
from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def company_ask(question: str) -> str:
    """Ask one question across every space you may read. Returns a cited answer or "I don't know"."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(_ask(get_db(), question, user=user, source="mcp"))
    except ValidationError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def client_record(client: str) -> str:
    """Client record for a client space you may read: account fields plus facts computed from memory."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().get_client_record(client, user=user))
    except (ForbiddenError, KeyError) as exc:
        return _err(str(exc))
