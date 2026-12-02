"""Phase 12.3 MCP tools: read the code graph (only spaces you may read). Entities are cited as C-<id>."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


def _run(fn: Callable[..., Any], *a: Any, **kw: Any) -> str:
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(fn(*a, user=user, **kw))
    except (ForbiddenError, ValidationError) as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))


def _kinds(kinds: str) -> list[str] | None:
    return [k.strip() for k in (kinds or "").split(",") if k.strip()] or None


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_search(query: str, space: str = "", kinds: str = "", limit: int = 20) -> str:
    """Find code entities (classes, methods, controllers, endpoints, tables, config keys...) by name, route or path.
    Searches every space you may read unless `space` is given. `kinds` is comma-separated, e.g. "controller,api_endpoint"."""
    return _run(get_db().code_search, query, space=space or None, kinds=_kinds(kinds), limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_entity_get(entity: str, limit: int = 30) -> str:
    """One code entity (e.g. "C-123") with its outgoing and incoming edges grouped by kind."""
    return _run(get_db().code_entity_get, entity, limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_graph_query(entity: str, direction: str = "both", edge_kinds: str = "", depth: int = 1, limit: int = 100) -> str:
    """Neighbours of an entity: direction out/in/both, optional edge kinds (calls,uses,maps_to,...), depth 1-2."""
    return _run(get_db().code_graph_query, entity, direction=direction, edge_kinds=_kinds(edge_kinds), depth=depth,
                limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_impact(entity: str, depth: int = 3, limit: int = 200) -> str:
    """What depends on an entity (callers, users of a table or EF context, implementers...) and the endpoints affected."""
    return _run(get_db().code_impact, entity, depth=depth, limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_path(space: str, start: str, end: str, max_hops: int = 6) -> str:
    """Shortest path between two code entities in one space (undirected over code_edges).
    `start` and `end` may be a C-id, qualified name, or name (fuzzy). Each hop is shown as
    --kind--> or <--kind--. `max_hops` defaults to 6 (cap 12). Citations are file:line."""
    return _run(get_db().code_path, start, end, space=space, max_hops=max_hops)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_changes(space: str, source: str = "", runs: int = 5) -> str:
    """Recent index runs for a space with the files added, modified or removed in each."""
    return _run(get_db().code_changes, space, source=source or None, runs=runs)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_source_status(space: str) -> str:
    """Code sources in a space: entity counts by kind, edges, stale memory links, last runs."""
    return _run(get_db().code_source_status, space)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_communities(space: str, source: str = "", limit: int = 30) -> str:
    """Clusters of closely connected code (largest first) with their most connected members."""
    return _run(get_db().code_communities, space, source=source or None, limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_god_nodes(space: str, kinds: str = "", limit: int = 20) -> str:
    """The most connected classes/controllers/tables in a space (likely hotspots)."""
    return _run(get_db().code_god_nodes, space, kinds=_kinds(kinds), limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_endpoints(space: str, query: str = "", authorize: str = "", filter_attr: str = "", verb: str = "",
                   limit: int = 50, offset: int = 0) -> str:
    """HTTP endpoints in a space: route, verbs, [Authorize], filter attributes. authorize = "yes"/"no"; filter_attr e.g. "SuperAccess"."""
    auth = {"yes": True, "true": True, "no": False, "false": False}.get((authorize or "").strip().lower())
    return _run(get_db().code_endpoints, space, query=query, authorize=auth, filter_name=filter_attr, verb=verb,
                limit=limit, offset=offset)


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_code_link(memory_id: int, entity: str, relation: str = "mentions") -> str:
    """Link a memory to a code entity in the same space (relation: mentions, implements, verified_by). Linking an
    existing (stale) link again re-verifies it. The memory itself is never changed."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().memory_code_link(memory_id, entity, actor=user, relation=relation))
    except (ForbiddenError, ValidationError) as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_code_unlink(memory_id: int, entity: str, relation: str = "") -> str:
    """Remove a memory's link to a code entity (all relations unless `relation` is given)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().memory_code_unlink(memory_id, entity, actor=user, relation=relation))
    except (ForbiddenError, ValidationError) as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_code_links(memory_id: int) -> str:
    """Code entities linked to a memory, with stale flags (the code changed since the link was made)."""
    return _run(get_db().memory_code_links, memory_id)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_link_suggest(memory_id: int, limit: int = 10) -> str:
    """Proposed code links for a memory: entities in its space whose exact name appears in the text. Nothing is
    linked until you call memory_code_link."""
    return _run(get_db().code_link_suggest, memory_id, limit=limit)


@mcp.tool()
@requires(Permission.MEMORY_READ)
def code_stale_links(space: str, limit: int = 100) -> str:
    """Memories whose linked code changed or was removed since linking ("needs review")."""
    return _run(get_db().code_stale_links, space, limit=limit)
