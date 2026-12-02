"""Bootstrap UI + JSON API for reusable feature modules."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.models import (
    MODULE_CATEGORIES,
    MODULE_FILE_KINDS,
    MODULE_STACKS,
    MODULE_STATUSES,
    ForbiddenError,
    ValidationError,
)
from central_brain.web.ui import (
    _base,
    _caps,
    _dt_int,
    _esc,
    _options,
    _project_field,
    _render,
    _require_user,
    _write_project_field,
)


def _mod_edit_link(mid: Any, project: Any, caps: Any) -> str:
    from central_brain.rbac import P

    if caps is not None and not caps.can(P.MODULE_WRITE, str(project or "")):
        return ""
    return f'<a class="btn btn-sm btn-outline-secondary" href="/modules/{_esc(mid)}/edit">Edit</a>'


def _module_table(modules: list, caps: Any = None) -> str:
    if not modules:
        return '<div class="alert alert-secondary">No modules.</div>'
    parts = [
        '<div class="table-responsive"><table class="table table-striped table-hover align-middle">'
        "<thead><tr>"
        "<th>ID</th><th>Project</th><th>Slug</th><th>Title</th>"
        "<th>Category</th><th>Stack</th><th>Files</th><th>Status</th><th></th>"
        "</tr></thead><tbody>"
    ]
    for m in modules:
        d = m.to_dict() if hasattr(m, "to_dict") else m
        parts.append(
            "<tr>"
            f"<td>{_esc(d['id'])}</td>"
            f"<td>{_esc(d['project'])}</td>"
            f"<td><code>{_esc(d['slug'])}</code></td>"
            f"<td>{_esc(d['title'])}</td>"
            f"<td>{_esc(d['category'])}</td>"
            f"<td>{_esc(d['stack'])}</td>"
            f"<td>{_esc(d['file_count'])}</td>"
            f"<td><span class=\"badge text-bg-secondary\">{_esc(d['status'])}</span></td>"
            f'<td class="text-nowrap">'
            f'<a class="btn btn-sm btn-outline-primary" href="/modules/{_esc(d["id"])}">View</a> '
            + _mod_edit_link(d["id"], d.get("project"), caps)
            + "</td></tr>"
        )
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _module_datatable_row(m: Any, caps: Any = None) -> dict[str, Any]:
    d = m.to_dict() if hasattr(m, "to_dict") else m
    mid = d["id"]
    return {
        "id": mid,
        "project": d.get("project") or "",
        "slug": f"<code>{_esc(d.get('slug') or '')}</code>",
        "title": d.get("title") or "",
        "category": d.get("category") or "",
        "stack": d.get("stack") or "",
        "file_count": d.get("file_count") or 0,
        "status": (
            f'<span class="badge text-bg-secondary">{_esc(d.get("status") or "")}</span>'
        ),
        "actions": (
            f'<span class="text-nowrap">'
            f'<a class="btn btn-sm btn-outline-primary" href="/modules/{_esc(mid)}">View</a> '
            + _mod_edit_link(mid, d.get("project"), caps)
            + "</span>"
        ),
    }


def _file_download_basename(path: str) -> str:
    name = Path(str(path or "").replace("\\", "/")).name.strip() or "file"
    return name.replace('"', "").replace("\r", "").replace("\n", "")


def _file_media_type(path: str) -> str:
    ext = Path(str(path or "")).suffix.lower()
    return {
        ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".cs": "text/plain; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".ts": "text/plain; charset=utf-8",
        ".tsx": "text/plain; charset=utf-8",
        ".jsx": "text/plain; charset=utf-8",
        ".py": "text/x-python; charset=utf-8",
        ".html": "application/octet-stream",
        ".htm": "application/octet-stream",
        ".css": "text/css; charset=utf-8",
        ".xml": "application/xml; charset=utf-8",
        ".yml": "text/yaml; charset=utf-8",
        ".yaml": "text/yaml; charset=utf-8",
        ".sql": "text/plain; charset=utf-8",
    }.get(ext, "application/octet-stream")


def _file_table(
    module_id: int, files: list, *, can_write: bool = True, can_delete: bool = True
) -> str:
    if not files:
        return '<div class="alert alert-secondary mb-0">No files yet. Add code, UI, docs, or config.</div>'
    parts = [
        '<div class="table-responsive"><table class="table table-sm table-striped align-middle mb-0">'
        "<thead><tr>"
        "<th>Path</th><th>Kind</th><th>Size</th><th></th>"
        "</tr></thead><tbody>"
    ]
    for f in files:
        d = f.to_dict() if hasattr(f, "to_dict") else f
        fid = _esc(d["id"])
        size = len(d["content"].encode("utf-8"))
        parts.append(
            "<tr>"
            f"<td><code>{_esc(d['path'])}</code></td>"
            f"<td>{_esc(d['kind'])}</td>"
            f"<td>{size} B</td>"
            f'<td class="text-nowrap">'
            f'<button type="button" class="btn btn-sm btn-outline-info me-1" '
            f'data-module-file-id="{fid}">Details</button>'
            f'<a class="btn btn-sm btn-outline-success me-1" '
            f'href="/modules/{module_id}/files/{fid}/download">Download</a>'
            + (
                f'<a class="btn btn-sm btn-outline-secondary me-1" '
                f'href="/modules/{module_id}/files/{fid}/edit">Edit</a>'
                if can_write
                else ""
            )
            + (
                f'<form method="post" action="/modules/{module_id}/files/{fid}/delete" '
                f'class="d-inline" onsubmit="return confirm(\'Delete this file?\');">'
                f'<button type="submit" class="btn btn-sm btn-outline-danger">Delete</button>'
                f"</form>"
                if can_delete
                else ""
            )
            + "</td></tr>"
        )
    parts.append("</tbody></table></div>")
    return "".join(parts)


def _module_form_body(
    *,
    heading: str,
    form_action: str,
    project_field: str,
    slug: str,
    title: str,
    description: str,
    category: str,
    stack: str,
    version: str,
    status: str,
    incorporate_notes: str,
    submit_label: str,
    slug_readonly: bool = False,
    extra: str = "",
) -> str:
    return _render(
        "modules_form.html",
        heading=heading,
        form_action=form_action,
        project_field=project_field,
        slug=_esc(slug),
        title=_esc(title),
        description=_esc(description),
        category_options=_options(MODULE_CATEGORIES, category),
        stack_options=_options(MODULE_STACKS, stack),
        version=_esc(version),
        status_options=_options(MODULE_STATUSES, status),
        incorporate_notes=_esc(incorporate_notes),
        submit_label=submit_label,
        slug_readonly="readonly" if slug_readonly else "",
        extra=extra,
    )


def create_module_routes(db: Database) -> list[Route]:
    async def modules_index(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()
        category = request.query_params.get("category", "").strip()
        status = request.query_params.get("status", "active").strip() or "active"
        message = request.query_params.get("message", "")
        error = request.query_params.get("error", "")
        status_opts = (
            f'<option value="active"{" selected" if status == "active" else ""}>active</option>'
            f'<option value="all"{" selected" if status == "all" else ""}>all</option>'
            f'<option value="archived"{" selected" if status == "archived" else ""}>archived</option>'
        )
        body = _render(
            "modules_index.html",
            gates=_caps(user).gates(),
            project_field=_project_field(
                user, db, project, allow_empty=True, required=False, label="Project"
            ),
            category_options=_options(MODULE_CATEGORIES, category),
            status_options=status_opts,
        )
        return HTMLResponse(
            _base("Modules", body, message=message, error=error, user=user)
        )

    async def api_modules_datatable(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        qp = request.query_params
        draw = _dt_int(qp, "draw", 1)
        start = max(0, _dt_int(qp, "start", 0))
        length = _dt_int(qp, "length", 25)
        if length < 0:
            length = 25
        length = max(1, min(length, 100))
        project = qp.get("project", "").strip()
        category = qp.get("category", "").strip()
        status = (qp.get("status", "active") or "active").strip()
        q = (qp.get("search[value]") or qp.get("q") or "").strip()
        col_idx = _dt_int(qp, "order[0][column]", 0)
        col_data = (qp.get(f"columns[{col_idx}][data]") or "").strip().lower()
        allowed_order = {
            "id",
            "project",
            "slug",
            "title",
            "category",
            "stack",
            "status",
            "updated_at",
            "file_count",
        }
        order_by = col_data if col_data in allowed_order else "id"
        order_dir = (qp.get("order[0][dir]") or "desc").strip().lower()
        try:
            records_total = db.count_modules(
                user, project=project, category=category, status=status, q=""
            )
            records_filtered = db.count_modules(
                user, project=project, category=category, status=status, q=q
            )
            modules = db.list_modules(
                user,
                project=project,
                category=category,
                status=status,
                limit=length,
                offset=start,
                q=q,
                order_by=order_by,
                order_dir=order_dir,
            )
            return JSONResponse(
                {
                    "draw": draw,
                    "recordsTotal": records_total,
                    "recordsFiltered": records_filtered,
                    "data": [_module_datatable_row(m, _caps(user)) for m in modules],
                }
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def modules_new_get(request: Request) -> Response:
        user = _require_user(request)
        body = _module_form_body(
            heading="New module",
            form_action="/modules/new",
            project_field=_write_project_field(user, db),
            slug="",
            title="",
            description="",
            category="other",
            stack="mixed",
            version="1.0.0",
            status="active",
            incorporate_notes="",
            submit_label="Create module",
        )
        return HTMLResponse(_base("New module", body, user=user))

    async def modules_new_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            mod = db.save_module(
                project=str(form.get("project", "")),
                slug=str(form.get("slug", "")),
                title=str(form.get("title", "")),
                description=str(form.get("description", "")),
                category=str(form.get("category", "")),
                stack=str(form.get("stack", "")),
                version=str(form.get("version", "1.0.0")),
                incorporate_notes=str(form.get("incorporate_notes", "")),
                status=str(form.get("status", "active")),
                user=user,
            )
            return RedirectResponse(
                f"/modules/{mod.id}?message=" + quote("Module created"),
                status_code=303,
            )
        except (ValidationError, ForbiddenError, ValueError) as exc:
            body = _module_form_body(
                heading="New module",
                form_action="/modules/new",
                project_field=_write_project_field(
                    user, db, str(form.get("project", ""))
                ),
                slug=str(form.get("slug", "")),
                title=str(form.get("title", "")),
                description=str(form.get("description", "")),
                category=str(form.get("category", "other")),
                stack=str(form.get("stack", "mixed")),
                version=str(form.get("version", "1.0.0")),
                status=str(form.get("status", "active")),
                incorporate_notes=str(form.get("incorporate_notes", "")),
                submit_label="Create module",
            )
            return HTMLResponse(
                _base("New module", body, error=str(exc), user=user),
                status_code=400,
            )

    async def modules_show(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        try:
            mod = db.require_module_access(user, module_id)
        except KeyError:
            return HTMLResponse(
                _base(
                    "Not found",
                    '<div class="alert alert-warning">Module not found.</div>',
                    user=user,
                ),
                status_code=404,
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    f'<div class="alert alert-danger">{_esc(exc)}</div>',
                    user=user,
                ),
                status_code=403,
            )
        files = db.list_module_files(module_id)
        d = mod.to_dict()
        gates = _caps(user).gates(mod.project)
        body = _render(
            "modules_show.html",
            gates=gates,
            id=d["id"],
            title=_esc(d["title"]),
            project=_esc(d["project"]),
            slug=_esc(d["slug"]),
            category=_esc(d["category"]),
            stack=_esc(d["stack"]),
            version=_esc(d["version"]),
            status=_esc(d["status"]),
            file_count=_esc(d["file_count"]),
            description=_esc(d["description"] or "(no description)"),
            incorporate_notes=_esc(
                d["incorporate_notes"] or "(no incorporate notes yet)"
            ),
            created_at=_esc(d["created_at"]),
            updated_at=_esc(d["updated_at"]),
            file_rows=_file_table(
                module_id,
                files,
                can_write=gates["module.write"],
                can_delete=gates["module.delete"],
            ),
        )
        return HTMLResponse(
            _base(
                d["title"],
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def modules_edit_get(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        try:
            mod = db.require_module_access(user, module_id)
        except KeyError:
            return HTMLResponse(
                _base(
                    "Not found",
                    '<div class="alert alert-warning">Module not found.</div>',
                    user=user,
                ),
                status_code=404,
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    f'<div class="alert alert-danger">{_esc(exc)}</div>',
                    user=user,
                ),
                status_code=403,
            )
        d = mod.to_dict()
        body = _module_form_body(
            heading=f"Edit module #{d['id']}",
            form_action=f"/modules/{module_id}/update",
            project_field=(
                f'<label class="form-label">Project</label>'
                f'<input type="text" class="form-control" value="{_esc(d["project"])}" '
                f"readonly disabled />"
                f'<input type="hidden" name="project" value="{_esc(d["project"])}" />'
            ),
            slug=d["slug"],
            title=d["title"],
            description=d["description"],
            category=d["category"],
            stack=d["stack"],
            version=d["version"],
            status=d["status"],
            incorporate_notes=d["incorporate_notes"],
            submit_label="Save changes",
        )
        return HTMLResponse(_base("Edit module", body, user=user))

    async def modules_update(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        form = await request.form()
        try:
            db.require_module_access(user, module_id)
            # Form always sends all fields — apply them (empty description/notes allowed).
            from central_brain.db.database import utc_now
            from central_brain.models import (
                validate_description,
                validate_incorporate_notes,
                validate_module_category,
                validate_module_slug,
                validate_module_stack,
                validate_module_status,
                validate_module_title,
                validate_module_version,
            )

            title = validate_module_title(str(form.get("title", "")))
            slug = validate_module_slug(str(form.get("slug", "")))
            category = validate_module_category(str(form.get("category", "")))
            stack = validate_module_stack(str(form.get("stack", "")))
            version = validate_module_version(str(form.get("version", "1.0.0")))
            status = validate_module_status(str(form.get("status", "active")))
            description = validate_description(str(form.get("description", "")))
            notes = validate_incorporate_notes(
                str(form.get("incorporate_notes", ""))
            )
            existing = db.get_module(module_id)
            assert existing is not None
            if slug != existing.slug:
                conflict = db.get_module_by_slug(existing.project, slug)
                if conflict and conflict.id != module_id:
                    raise ValueError(
                        f"Module slug '{slug}' already exists in project "
                        f"'{existing.project}'"
                    )
            now = utc_now()
            with db.connect() as conn:
                conn.execute(
                    """
                    UPDATE modules
                    SET slug = ?, title = ?, description = ?, category = ?,
                        stack = ?, version = ?, incorporate_notes = ?,
                        status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        slug,
                        title,
                        description,
                        category,
                        stack,
                        version,
                        notes,
                        status,
                        now,
                        module_id,
                    ),
                )
            return RedirectResponse(
                f"/modules/{module_id}?message=" + quote("Updated"),
                status_code=303,
            )
        except KeyError:
            return RedirectResponse(
                "/modules?error=" + quote("Module not found"), status_code=303
            )
        except (ValidationError, ForbiddenError, ValueError) as exc:
            return RedirectResponse(
                f"/modules/{module_id}/edit?error=" + quote(str(exc)),
                status_code=303,
            )

    async def modules_delete(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        try:
            if not db.delete_module(module_id, user=user):
                return RedirectResponse(
                    "/modules?error=" + quote("Module not found"), status_code=303
                )
            return RedirectResponse(
                "/modules?message=" + quote("Deleted"), status_code=303
            )
        except ForbiddenError as exc:
            return RedirectResponse(
                f"/modules/{module_id}?error=" + quote(str(exc)), status_code=303
            )
        except KeyError:
            return RedirectResponse(
                "/modules?error=" + quote("Module not found"), status_code=303
            )

    async def modules_export_zip(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        try:
            payload = db.get_module_export(module_id, user=user)
        except KeyError:
            return HTMLResponse(
                _base(
                    "Not found",
                    '<div class="alert alert-warning">Module not found.</div>',
                    user=user,
                ),
                status_code=404,
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    f'<div class="alert alert-danger">{_esc(exc)}</div>',
                    user=user,
                ),
                status_code=403,
            )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in payload.get("files") or []:
                zf.writestr(f["path"], f["content"])
            readme = (
                f"# {payload['title']}\n\n"
                f"Slug: `{payload['slug']}`\n"
                f"Version: {payload['version']}\n"
                f"Category: {payload['category']}\n"
                f"Stack: {payload['stack']}\n\n"
                f"{payload.get('description') or ''}\n\n"
                f"## Incorporate notes\n\n"
                f"{payload.get('incorporate_notes') or ''}\n"
            )
            zf.writestr("MODULE.md", readme)
        data = buf.getvalue()
        filename = f"{payload['slug']}-v{payload['version']}.zip"
        return Response(
            data,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            },
        )

    async def files_new_get(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        try:
            db.require_module_access(user, module_id)
        except KeyError:
            return HTMLResponse(
                _base(
                    "Not found",
                    '<div class="alert alert-warning">Module not found.</div>',
                    user=user,
                ),
                status_code=404,
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    f'<div class="alert alert-danger">{_esc(exc)}</div>',
                    user=user,
                ),
                status_code=403,
            )
        body = _render(
            "module_file_form.html",
            heading="Add file",
            form_action=f"/modules/{module_id}/files/new",
            module_id=module_id,
            path="",
            kind_options=_options(MODULE_FILE_KINDS, "code"),
            content="",
            submit_label="Save file",
        )
        return HTMLResponse(_base("Add file", body, user=user))

    async def files_new_post(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        form = await request.form()
        try:
            db.save_module_file(
                module_id,
                path=str(form.get("path", "")),
                kind=str(form.get("kind", "code")),
                content=str(form.get("content", "")),
                user=user,
            )
            return RedirectResponse(
                f"/modules/{module_id}?message=" + quote("File saved"),
                status_code=303,
            )
        except KeyError:
            return RedirectResponse(
                "/modules?error=" + quote("Module not found"), status_code=303
            )
        except (ValidationError, ForbiddenError, ValueError) as exc:
            body = _render(
                "module_file_form.html",
                heading="Add file",
                form_action=f"/modules/{module_id}/files/new",
                module_id=module_id,
                path=_esc(form.get("path", "")),
                kind_options=_options(
                    MODULE_FILE_KINDS, str(form.get("kind", "code"))
                ),
                content=_esc(form.get("content", "")),
                submit_label="Save file",
            )
            return HTMLResponse(
                _base("Add file", body, error=str(exc), user=user),
                status_code=400,
            )

    async def files_edit_get(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        file_id = int(request.path_params["file_id"])
        try:
            db.require_module_access(user, module_id)
            mf = db.get_module_file(file_id)
            if mf is None or mf.module_id != module_id:
                raise KeyError("file")
        except KeyError:
            return HTMLResponse(
                _base(
                    "Not found",
                    '<div class="alert alert-warning">File not found.</div>',
                    user=user,
                ),
                status_code=404,
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    f'<div class="alert alert-danger">{_esc(exc)}</div>',
                    user=user,
                ),
                status_code=403,
            )
        d = mf.to_dict()
        body = _render(
            "module_file_form.html",
            heading=f"Edit file #{d['id']}",
            form_action=f"/modules/{module_id}/files/{file_id}/update",
            module_id=module_id,
            path=_esc(d["path"]),
            kind_options=_options(MODULE_FILE_KINDS, d["kind"]),
            content=_esc(d["content"]),
            submit_label="Save file",
        )
        return HTMLResponse(_base("Edit file", body, user=user))

    async def files_update(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        file_id = int(request.path_params["file_id"])
        form = await request.form()
        try:
            db.require_module_access(user, module_id)
            mf = db.get_module_file(file_id)
            if mf is None or mf.module_id != module_id:
                raise KeyError(f"Module file {file_id} not found")
            db.update_module_file(
                file_id,
                path=str(form.get("path", "")),
                kind=str(form.get("kind", "")),
                content=str(form.get("content", "")),
                user=user,
            )
            return RedirectResponse(
                f"/modules/{module_id}?message=" + quote("File updated"),
                status_code=303,
            )
        except KeyError:
            return RedirectResponse(
                f"/modules/{module_id}?error=" + quote("File not found"),
                status_code=303,
            )
        except (ValidationError, ForbiddenError, ValueError) as exc:
            return RedirectResponse(
                f"/modules/{module_id}/files/{file_id}/edit?error="
                + quote(str(exc)),
                status_code=303,
            )

    async def files_delete(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        file_id = int(request.path_params["file_id"])
        try:
            db.require_module_access(user, module_id)
            mf = db.get_module_file(file_id)
            if mf is None or mf.module_id != module_id:
                raise KeyError("file")
            db.delete_module_file(file_id, user=user)
            return RedirectResponse(
                f"/modules/{module_id}?message=" + quote("File deleted"),
                status_code=303,
            )
        except KeyError:
            return RedirectResponse(
                f"/modules/{module_id}?error=" + quote("File not found"),
                status_code=303,
            )
        except ForbiddenError as exc:
            return RedirectResponse(
                f"/modules/{module_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def files_download(request: Request) -> Response:
        user = _require_user(request)
        module_id = int(request.path_params["module_id"])
        file_id = int(request.path_params["file_id"])
        try:
            db.require_module_access(user, module_id)
            mf = db.get_module_file(file_id)
            if mf is None or mf.module_id != module_id:
                return HTMLResponse(
                    _base(
                        "Not found",
                        '<div class="alert alert-warning">File not found.</div>',
                        user=user,
                    ),
                    status_code=404,
                )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base(
                    "Forbidden",
                    f'<div class="alert alert-danger">{_esc(exc)}</div>',
                    user=user,
                ),
                status_code=403,
            )
        filename = _file_download_basename(mf.path)
        return Response(
            mf.content.encode("utf-8"),
            media_type=_file_media_type(mf.path),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # --- JSON API ---

    async def api_modules_list(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        project = request.query_params.get("project", "").strip()
        category = request.query_params.get("category", "").strip()
        status = request.query_params.get("status", "active").strip() or "active"
        try:
            modules = db.list_modules(
                user, project=project, category=category, status=status
            )
            return JSONResponse(
                {"modules": [m.to_dict() for m in modules]}
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_modules_create(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        try:
            body: dict[str, Any] = await request.json()
            mod = db.save_module(
                project=str(body.get("project", "")),
                slug=str(body.get("slug", "")),
                title=str(body.get("title", "")),
                description=str(body.get("description", "")),
                category=str(body.get("category", "")),
                stack=str(body.get("stack", "")),
                version=str(body.get("version", "1.0.0")),
                incorporate_notes=str(body.get("incorporate_notes", "")),
                status=str(body.get("status", "active")),
                user=user,
            )
            return JSONResponse(mod.to_dict(), status_code=201)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_modules_get(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        try:
            payload = db.get_module_export(module_id, user=user)
            return JSONResponse(payload)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_modules_update(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        try:
            body: dict[str, Any] = await request.json()
            mod = db.update_module(
                module_id,
                title=str(body.get("title", "")),
                description=str(body.get("description", "")),
                category=str(body.get("category", "")),
                stack=str(body.get("stack", "")),
                version=str(body.get("version", "")),
                incorporate_notes=str(body.get("incorporate_notes", "")),
                status=str(body.get("status", "")),
                slug=str(body.get("slug", "")),
                user=user,
            )
            return JSONResponse(mod.to_dict())
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_modules_delete(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        try:
            if not db.delete_module(module_id, user=user):
                return JSONResponse(
                    {"error": f"Module {module_id} not found"}, status_code=404
                )
            return JSONResponse({"deleted": module_id})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_modules_export(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        try:
            payload = db.get_module_export(module_id, user=user)
            return JSONResponse(payload)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_module_file_save(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        try:
            body: dict[str, Any] = await request.json()
            mf = db.save_module_file(
                module_id,
                path=str(body.get("path", "")),
                kind=str(body.get("kind", "code")),
                content=str(body.get("content", "")),
                user=user,
            )
            return JSONResponse(mf.to_dict(), status_code=201)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_module_file_get(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        file_id = int(request.path_params["file_id"])
        try:
            db.require_module_access(user, module_id)
            mf = db.get_module_file(file_id)
            if mf is None or mf.module_id != module_id:
                return JSONResponse(
                    {"error": f"Module file {file_id} not found"}, status_code=404
                )
            return JSONResponse({"file": mf.to_dict()})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_module_file_delete(request: Request) -> Response:
        user = getattr(request.state, "user", None)
        if user is None:
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        module_id = int(request.path_params["module_id"])
        file_id = int(request.path_params["file_id"])
        try:
            db.require_module_access(user, module_id)
            mf = db.get_module_file(file_id)
            if mf is None or mf.module_id != module_id:
                return JSONResponse(
                    {"error": f"Module file {file_id} not found"}, status_code=404
                )
            db.delete_module_file(file_id, user=user)
            return JSONResponse({"deleted": file_id})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    return [
        Route("/modules", modules_index, methods=["GET"]),
        Route("/modules/new", modules_new_get, methods=["GET"]),
        Route("/modules/new", modules_new_post, methods=["POST"]),
        Route("/modules/{module_id:int}", modules_show, methods=["GET"]),
        Route("/modules/{module_id:int}/edit", modules_edit_get, methods=["GET"]),
        Route("/modules/{module_id:int}/update", modules_update, methods=["POST"]),
        Route("/modules/{module_id:int}/delete", modules_delete, methods=["POST"]),
        Route("/modules/{module_id:int}/export", modules_export_zip, methods=["GET"]),
        Route("/modules/{module_id:int}/files/new", files_new_get, methods=["GET"]),
        Route("/modules/{module_id:int}/files/new", files_new_post, methods=["POST"]),
        Route(
            "/modules/{module_id:int}/files/{file_id:int}/edit",
            files_edit_get,
            methods=["GET"],
        ),
        Route(
            "/modules/{module_id:int}/files/{file_id:int}/update",
            files_update,
            methods=["POST"],
        ),
        Route(
            "/modules/{module_id:int}/files/{file_id:int}/delete",
            files_delete,
            methods=["POST"],
        ),
        Route(
            "/modules/{module_id:int}/files/{file_id:int}/download",
            files_download,
            methods=["GET"],
        ),
        Route("/api/modules", api_modules_list, methods=["GET"]),
        Route("/api/modules/datatable", api_modules_datatable, methods=["GET"]),
        Route("/api/modules", api_modules_create, methods=["POST"]),
        Route("/api/modules/{module_id:int}", api_modules_get, methods=["GET"]),
        Route("/api/modules/{module_id:int}", api_modules_update, methods=["PATCH"]),
        Route("/api/modules/{module_id:int}", api_modules_delete, methods=["DELETE"]),
        Route(
            "/api/modules/{module_id:int}/export",
            api_modules_export,
            methods=["GET"],
        ),
        Route(
            "/api/modules/{module_id:int}/files",
            api_module_file_save,
            methods=["POST"],
        ),
        Route(
            "/api/modules/{module_id:int}/files/{file_id:int}",
            api_module_file_get,
            methods=["GET"],
        ),
        Route(
            "/api/modules/{module_id:int}/files/{file_id:int}",
            api_module_file_delete,
            methods=["DELETE"],
        ),
    ]
