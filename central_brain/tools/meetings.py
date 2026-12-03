"""Wave B 4.2.0 MCP tools: meetings_search, meetings_get, meetings_ingest."""

from __future__ import annotations

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def meetings_search(q: str = "", project: str = "", limit: int = 50) -> str:
    """Search meeting notes and transcripts in spaces you may read (title and text)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rows = get_db().list_meetings(user, q=q, project=project, limit=limit)
        return _ok({"count": len(rows), "meetings": rows})
    except (ValidationError, ForbiddenError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def meetings_get(meeting_id: int) -> str:
    """Return one meeting (normalized text, extracted items and their draft status)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().get_meeting(int(meeting_id), user=user))
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def meetings_ingest(
    project: str,
    text: str,
    title: str = "",
    occurred_on: str = "",
    source_name: str = "",
    media_type: str = "",
) -> str:
    """Store meeting notes or a transcript (txt, md, or WEBVTT text) in a space you may write.

    The Memory Firewall checks the text first. Decisions and action items found in it
    become pending drafts that a person must confirm; nothing becomes a memory directly.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        rec = get_db().ingest_meeting(
            user,
            project=project,
            title=title,
            data=text,
            occurred_on=occurred_on or None,
            source_name=source_name,
            media_type=media_type or ("vtt" if text.lstrip().upper().startswith("WEBVTT") else "paste"),
        )
        rec.pop("body", None)
        return _ok(rec)
    except (ForbiddenError, KeyError, ValidationError, ValueError) as exc:
        return _err(str(exc))
