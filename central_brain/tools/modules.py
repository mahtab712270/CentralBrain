"""Module pack MCP tools."""

from __future__ import annotations

from typing import Any

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MODULE_READ)
def module_list(
    project: str,
    category: str = "",
    status: str = "active",
) -> str:
    """List active modules for a project (summaries, no file bodies)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        modules = get_db().list_modules(
            user, project=project, category=category, status=status
        )
        return _ok(
            {
                "project": project,
                "modules": [m.to_dict() for m in modules],
            }
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_READ)
def module_search(
    query: str,
    project: str = "",
    category: str = "",
    limit: int = 10,
    mode: str = "hybrid",
) -> str:
    """Search active modules (keyword / semantic / hybrid). Default hybrid."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        modules = get_db().search_modules(
            query,
            project=project,
            category=category,
            limit=limit,
            user=user,
            mode=mode,
        )
        return _ok(
            {
                "query": query,
                "mode": mode or "hybrid",
                "modules": [m.to_dict() for m in modules],
            }
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_READ)
def module_get(module_id: int) -> str:
    """Return a module with all files — use to copy a feature into another project."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        payload = get_db().get_module_export(module_id, user=user)
        return _ok(payload)
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_READ)
def module_plan(
    module_id: int,
    target_stack: str = "",
    target_notes: str = "",
) -> str:
    """LLM incorporate plan for a module (file map, adaptations, conflicts). Read-only."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.module_planner import plan_module_incorporate

        return _ok(
            plan_module_incorporate(
                get_db(),
                module_id,
                user=user,
                target_stack=target_stack,
                target_notes=target_notes,
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_WRITE)
def module_save(
    project: str,
    slug: str,
    title: str,
    category: str,
    stack: str,
    description: str = "",
    version: str = "1.0.0",
    incorporate_notes: str = "",
) -> str:
    """Create a reusable feature module (metadata only; add files with module_file_save)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        mod = get_db().save_module(
            project=project,
            slug=slug,
            title=title,
            category=category,
            stack=stack,
            description=description,
            version=version,
            incorporate_notes=incorporate_notes,
            user=user,
        )
        return _ok(mod.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_WRITE)
def module_update(
    module_id: int,
    title: str = "",
    description: str = "",
    category: str = "",
    stack: str = "",
    version: str = "",
    incorporate_notes: str = "",
    status: str = "",
    slug: str = "",
) -> str:
    """Update module metadata. Empty strings leave fields unchanged."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        mod = get_db().update_module(
            module_id,
            title=title,
            description=description,
            category=category,
            stack=stack,
            version=version,
            incorporate_notes=incorporate_notes,
            status=status,
            slug=slug,
            user=user,
        )
        return _ok(mod.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_WRITE)
def module_file_save(
    module_id: int,
    path: str,
    content: str,
    kind: str = "code",
) -> str:
    """Add or replace a file in a module by relative path."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        mf = get_db().save_module_file(
            module_id, path=path, kind=kind, content=content, user=user
        )
        return _ok(mf.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_DELETE)
def module_file_delete(module_id: int, file_id: int) -> str:
    """Remove a file from a module."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        get_db().require_module_access(user, module_id)
        mf = get_db().get_module_file(file_id)
        if mf is None or mf.module_id != module_id:
            return _err(f"Module file {file_id} not found")
        deleted = get_db().delete_module_file(file_id, user=user)
        if not deleted:
            return _err(f"Module file {file_id} not found")
        return _ok({"deleted": file_id})
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_DELETE)
def module_delete(module_id: int) -> str:
    """Permanently delete a module and all its files."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        deleted = get_db().delete_module(module_id, user=user)
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    if not deleted:
        return _err(f"Module {module_id} not found")
    return _ok({"deleted": module_id})



@mcp.tool()
@requires(Permission.MODULE_READ)
def module_manifest_get(module_id: int) -> str:
    """Phase 13.5: the module manifest (version, stacks, dependencies, config keys, DB/API changes, provides,
    known conflicts, install/remove steps, tests, checksums, changelog) and any checksum drift."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.module_intel import get_manifest

        return _ok(get_manifest(get_db(), module_id, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_WRITE)
def module_manifest_save(module_id: int, manifest: dict[str, Any]) -> str:
    """Phase 13.5: validate and store the manifest (as module.manifest.json); checksums are recomputed.
    required_config holds config keys only, never values."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.module_intel import save_manifest

        return _ok(save_manifest(get_db(), module_id, manifest, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MODULE_READ)
def module_compat_check(module_id: int, project: str) -> str:
    """Phase 13.5: can this module go into a space? Read-only check against the space's code graph:
    compatible yes/no, conflicts (name / route / table clashes, stack), missing dependencies and config keys,
    files touched, migration required. Installs nothing."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.module_intel import compat_check

        return _ok(compat_check(get_db(), module_id, project, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))
