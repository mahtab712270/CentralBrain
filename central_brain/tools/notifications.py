"""Wave B 4.4.0 MCP tools: notifications_list, notifications_mark_read (own notifications only)."""

from __future__ import annotations

from central_brain.models import ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def notifications_list(unread_only: bool = True, limit: int = 50) -> str:
    """Your in-app notifications: drafts awaiting review, stale code links, due action items, eval regressions."""
    user = _require_user()
    if isinstance(user, str):
        return user
    rows = get_db().list_notifications(user, unread_only=bool(unread_only), limit=limit)
    return _ok({"count": len(rows), "notifications": rows})


@mcp.tool()
@requires(Permission.MEMORY_READ)
def notifications_mark_read(notification_id: int = 0) -> str:
    """Mark one of your notifications as read (or all of them when notification_id is 0)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        n = get_db().mark_notifications_read(user, notification_id or None)
        return _ok({"marked": n})
    except (KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))
