"""Phase 11.2 MCP tools for bots: whoami, team_list, agent_context, memory_promote."""

from __future__ import annotations

from typing import Any

from central_brain.models import ForbiddenError, MemoryDraft, User, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp

AGENT_CONTEXT_PER_SECTION = 6
AGENT_CONTEXT_CHARS = 400


def _readable_projects(db: Any, user: User) -> list[str]:
    if user.is_super_admin:
        return [str(p["name"]) for p in db.list_projects(user=user)]
    return list(db.effective_project_scopes(user).keys())


def _identity(db: Any, user: User) -> dict[str, Any]:
    scopes = {} if user.is_super_admin else db.effective_project_scopes(user)
    out: dict[str, Any] = {
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "is_bot": user.is_service,
        "teams": [{"slug": t["slug"], "name": t["name"], "team_role": t["team_role"]}
                  for t in db.user_teams(user.id)],
        "spaces": [{"project": p, "role": s} for p, s in sorted(scopes.items(), key=lambda kv: kv[0].lower())],
    }
    if user.is_service:
        prof = db.get_bot_profile(user.id) or {}
        out["bot"] = {
            "team": prof.get("team"),
            "responsible": prof.get("owner_username"),
            "purpose": prof.get("purpose", ""),
            "platform": prof.get("platform", ""),
            "default_project": prof.get("default_project", ""),
            "status": prof.get("status", "active"),
            "limits": prof.get("limits") or db.bot_limits(user),
            "write_policy": "client and shared spaces: drafts for human review; private and team spaces: direct",
        }
    return out


@mcp.tool()
@requires(Permission.AUTHENTICATED)
def whoami() -> str:
    """Who am I: username, role, teams, spaces with my role, and (bots) profile and limits."""
    user = _require_user()
    if isinstance(user, str):
        return user
    return _ok(_identity(get_db(), user))


@mcp.tool()
@requires(Permission.AUTHENTICATED)
def team_list() -> str:
    """List teams. Admins see every team; everyone else sees their own teams."""
    user = _require_user()
    if isinstance(user, str):
        return user
    db = get_db()
    if user.is_org_admin:
        teams = [{"slug": t["slug"], "name": t["name"], "kind": t["kind"],
                  "members": t.get("member_count", 0), "spaces": t.get("grant_count", 0)}
                 for t in db.list_teams()]
    else:
        teams = [{"slug": t["slug"], "name": t["name"], "kind": t["kind"], "team_role": t["team_role"]}
                 for t in db.user_teams(user.id)]
    return _ok({"teams": teams, "count": len(teams)})


def _section(db: Any, user: User, project: str, focus: str, kind: str) -> dict[str, Any]:
    mems = db.context(project, user=user, focus_query=focus)[:AGENT_CONTEXT_PER_SECTION]
    return {
        "project": project,
        "kind": kind,
        "memories": [
            {"id": m.id, "category": m.category, "importance": m.importance,
             "content": (m.content or "")[:AGENT_CONTEXT_CHARS]}
            for m in mems
        ],
    }


@mcp.tool()
@requires(Permission.MEMORY_READ)
def agent_context(project: str = "", focus: str = "") -> str:
    """One compact briefing for an agent: my private space, my team spaces,
    the requested (or default) project, then the shared Studio space.

    Only spaces I can read are included. Read-only and fast.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.db.teams import private_space_name

        db = get_db()
        readable = set(_readable_projects(db, user))
        kinds: dict[str, str] = {}
        order: list[str] = []

        def add(name: str) -> None:
            if name and name in readable and name not in order:
                order.append(name)

        if user.is_service:
            add(private_space_name(user.username))
        for name in sorted(readable, key=str.lower):
            p = db.get_project_by_name(name)
            kinds[name] = p.kind if p is not None else "client"
        for name in sorted(readable, key=str.lower):
            if kinds.get(name) == "team":
                add(name)
        requested = (project or "").strip()
        if not requested and user.is_service:
            requested = (db.get_bot_profile(user.id) or {}).get("default_project") or ""
        if requested and requested not in readable:
            raise ForbiddenError(f"Forbidden: no access to project '{requested}'")
        add(requested)
        for name in sorted(readable, key=str.lower):
            if kinds.get(name) == "shared":
                add(name)
        sections = [_section(db, user, name, focus, kinds.get(name, "client")) for name in order]
        return _ok({
            "identity": {"username": user.username, "is_bot": user.is_service,
                         "teams": [t["slug"] for t in db.user_teams(user.id)]},
            "focus": focus,
            "sections": sections,
            "fast_path": True,
        })
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_promote(memory_id: int, target: str) -> str:
    """Copy a memory into another space (Editor on the target). Bots promoting into
    client/shared spaces create a draft for a person to confirm instead."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        out = get_db().promote_memory(int(memory_id), target, user=user)
        if isinstance(out, MemoryDraft):
            return _ok({"draft": out.to_dict(), "review_required": True, "promoted_from": int(memory_id)})
        return _ok({"memory": out.to_dict(), "promoted_from": int(memory_id)})
    except KeyError:
        return _err(f"Memory {memory_id} not found")
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))
