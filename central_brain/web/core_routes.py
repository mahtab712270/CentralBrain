"""Core web UI and HTTP API routes (memories, auth, projects, learning)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from central_brain.auth import COOKIE_NAME
from central_brain.db.database import Database
from central_brain.intelligence import reprocess as reprocess_jobs
from central_brain.models import (
    CATEGORIES,
    MODULE_CATEGORIES,
    SOURCES,
    STATUSES,
    ForbiddenError,
    User,
    ValidationError,
)

# Helpers and constants live in ui.py; imported lazily-safe because create_ui_routes
# only loads this module after ui.py has finished defining them.
from central_brain.rbac import P
from central_brain.web.ui import (
    _LAST_INGEST,
    NO_STORE_HEADERS,
    STATIC_DIR,
    _base,
    _caps,
    _cookie_secure,
    _dt_int,
    _esc,
    _importance_options,
    _json_for_script,
    _memory_datatable_row,
    _memory_table,
    _options,
    _pct_bar,
    _project_field,
    _project_multiselect,
    _project_names,
    _render,
    _require_admin,
    _require_stats,
    _require_super,
    _require_user,
    _write_project_field,
    apply_gates,
)


def _replay_html(rep: Any) -> str:
    """Phase 13.5: eval replay summary for a learning proposal card."""
    if not isinstance(rep, dict):
        return '<p class="small text-muted mb-2">No eval replay yet: approval needs one.</p>'
    if "current" not in rep:
        return f'<p class="small text-danger mb-2">Replay: {_esc(rep.get("reason", "not run"))}</p>'
    c, n, d = rep["current"], rep["proposed"], rep["delta"]
    cls = "success" if rep.get("ok") else "danger"
    return (f'<div class="small border border-{cls} rounded p-2 mb-2"><strong>Eval replay</strong> '
            f'({_esc(rep.get("ranker"))}, {_esc(c.get("questions"))} questions): Recall@5 {_esc(c.get("recall@5"))} '
            f'&rarr; {_esc(n.get("recall@5"))} ({_esc(d.get("recall@5"))}), MRR {_esc(c.get("mrr"))} &rarr; '
            f'{_esc(n.get("mrr"))} ({_esc(d.get("mrr"))}), IDK {_esc(n.get("idk_accuracy"))}. Affected queries: '
            f'{_esc(rep.get("affected_count"))}. Benefit: {_esc(rep.get("expected_benefit"))}. Risk: '
            f'{_esc(rep.get("regression_risk"))}.' + (f' {_esc(rep.get("note"))}' if rep.get("note") else "")
            + "".join(f'<br><span class="text-danger">{_esc(x)}</span>' for x in rep.get("problems") or [])
            + "</div>")


def create_core_routes(db: Database) -> list[Route]:
    from central_brain.web import caps as _caps_mod

    _caps_mod.bind_db(db)
    from central_brain.web.ui_claims import (
        claim_block,
        claim_form_fields,
        claim_kwargs_from_form,
        conflicts_block,
        history_block,
    )

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok", "probe": "live"})

    async def live(_: Request) -> Response:
        from central_brain.runtime.health import liveness_payload

        return JSONResponse(liveness_payload())

    async def ready(_: Request) -> Response:
        from central_brain.runtime.health import readiness_payload

        code, payload = readiness_payload(db)
        return JSONResponse(payload, status_code=code)

    async def metrics(_: Request) -> Response:
        from central_brain.runtime.metrics import render_prometheus

        return Response(render_prometheus(), media_type="text/plain; version=0.0.4")

    async def login_get(request: Request) -> Response:
        error = request.query_params.get("error", "")
        from central_brain.web.ui_sso import login_button_html

        body = _render("login.html").replace("</form>", "</form>" + login_button_html(), 1)
        return HTMLResponse(
            _base("Login", body, error=error, user=None, layout="auth")
        )

    async def login_post(request: Request) -> Response:
        form = await request.form()
        token = str(form.get("token", "")).strip()
        user = db.get_user_by_token(token) if token else None
        if user is None:
            return RedirectResponse("/login?error=Invalid+token", status_code=303)
        if user.is_service:
            return RedirectResponse(
                "/login?error=" + quote("Service accounts cannot sign in to the web UI"),
                status_code=303,
            )
        resp = RedirectResponse("/memories", status_code=303)
        resp.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(),
            max_age=60 * 60 * 24 * 30,
        )
        return resp

    async def logout(_: Request) -> Response:
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE_NAME, secure=_cookie_secure())
        from central_brain.sso import SESSION_COOKIE

        resp.delete_cookie(SESSION_COOKIE, secure=_cookie_secure())
        return resp

    async def root_redirect(_: Request) -> Response:
        return RedirectResponse("/memories", status_code=302)

    async def legacy_new(_: Request) -> Response:
        return RedirectResponse("/memories/new", status_code=302)

    async def legacy_memory(request: Request) -> Response:
        mid = request.path_params["memory_id"]
        return RedirectResponse(f"/memories/{mid}", status_code=302)

    async def legacy_admin(_: Request) -> Response:
        return RedirectResponse("/users", status_code=302)

    # --- Memories CRUD ---

    async def memories_index(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()
        status = request.query_params.get("status", "active").strip() or "active"
        message = request.query_params.get("message", "")
        error = request.query_params.get("error", "")
        status_opts = (
            f'<option value="active"{" selected" if status == "active" else ""}>active</option>'
            f'<option value="all"{" selected" if status == "all" else ""}>all</option>'
            f'<option value="superseded"{" selected" if status == "superseded" else ""}>superseded</option>'
            f'<option value="archived"{" selected" if status == "archived" else ""}>archived</option>'
        )
        body = _render(
            "memories_index.html",
            gates=_caps(user).gates(),
            project_field=_project_field(
                user, db, project, allow_empty=True, required=False, label="Project"
            ),
            status_options=status_opts,
        )
        return HTMLResponse(
            _base("Memories", body, message=message, error=error, user=user)
        )

    async def api_memories_datatable(request: Request) -> Response:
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
        status = (qp.get("status", "active") or "active").strip()
        q = (qp.get("search[value]") or qp.get("q") or "").strip()
        col_idx = _dt_int(qp, "order[0][column]", 0)
        col_data = (qp.get(f"columns[{col_idx}][data]") or "").strip().lower()
        allowed_order = {
            "id",
            "project",
            "category",
            "importance",
            "status",
            "updated_at",
        }
        order_by = col_data if col_data in allowed_order else "id"
        order_dir = (qp.get("order[0][dir]") or "desc").strip().lower()
        try:
            records_total = db.count_memories(
                user, project=project, status=status, q=""
            )
            records_filtered = db.count_memories(
                user, project=project, status=status, q=q
            )
            memories = db.list_memories(
                user,
                project=project,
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
                    "data": [_memory_datatable_row(m, _caps(user)) for m in memories],
                }
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def memories_new_get(request: Request) -> Response:
        user = _require_user(request)
        body = _render(
            "memories_form.html",
            heading="New memory",
            form_action="/memories/new",
            project_field=_write_project_field(user, db),
            category_options=_options(CATEGORIES, "decision"),
            importance_options=_importance_options(3),
            source_options=_options(SOURCES, "developer_confirmed"),
            status_options=_options(STATUSES, "active"),
            content="",
            submit_label="Save memory",
            claim_fields=claim_form_fields(),
            extra="",
        )
        return HTMLResponse(_base("New memory", body, user=user))

    async def memories_new_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            import os

            from central_brain.intelligence.memory import MemoryIntelligence

            claim = claim_kwargs_from_form(form)
            if claim.get("stability") == "moderate":
                claim.pop("stability")
            from central_brain.intelligence import firewall

            fw = firewall.gate(db, project=str(form.get("project", "")), category=str(form.get("category", "")),
                               content=str(form.get("content", "")), importance=str(form.get("importance", "3")),
                               source=str(form.get("source", "ai_inferred")), user=user,
                               scope=str(claim.get("scope") or ""), evidence=claim.get("evidence"), surface="ui")
            if fw["action"] == "reject":
                raise ValidationError(fw["message"])
            if fw["action"] == "draft":
                did = fw["result"].get("draft_id")
                return RedirectResponse(
                    f"/memories/drafts/{did}?message=" + quote("Held as a draft by the Memory Firewall: "
                                                               + "; ".join(fw["firewall"]["reasons"])[:300]),
                    status_code=303,
                )
            if not claim and (os.environ.get("MEMORY_PROPOSE_ON_SAVE") or "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            ):
                outcome = MemoryIntelligence(db).propose_with_auto_safe(
                    project=str(form.get("project", "")),
                    category=str(form.get("category", "")),
                    content=str(form.get("content", "")),
                    importance=str(form.get("importance", "3")),
                    source=str(form.get("source", "ai_inferred")),
                    user=user,
                )
                if outcome.get("auto_committed"):
                    mid = (outcome.get("memory") or {}).get("id")
                    return RedirectResponse(
                        f"/memories/{mid}?message=" + quote("Auto-committed (auto_safe SAVE)"),
                        status_code=303,
                    )
                did = outcome.get("draft_id")
                return RedirectResponse(
                    f"/memories/drafts/{did}?message=" + quote("Proposed as draft"),
                    status_code=303,
                )
            mem = db.save(
                project=str(form.get("project", "")),
                category=str(form.get("category", "")),
                content=str(form.get("content", "")),
                importance=str(form.get("importance", "3")),
                source=str(form.get("source", "ai_inferred")),
                user=user,
                **claim,
            )
            conflict_msg = ""
            try:
                from central_brain.intelligence.conflicts import after_write

                found = after_write(db, mem)
                if found:
                    conflict_msg = f" — {len(found)} possible conflict(s) detected"
            except Exception:
                conflict_msg = ""
            return RedirectResponse(
                f"/memories/{mem.id}?message=" + quote("Saved" + conflict_msg),
                status_code=303,
            )
        except (ValidationError, ForbiddenError, ValueError) as exc:
            body = _render(
                "memories_form.html",
                heading="New memory",
                form_action="/memories/new",
                project_field=_write_project_field(
                    user, db, str(form.get("project", ""))
                ),
                category_options=_options(
                    CATEGORIES, str(form.get("category", "decision"))
                ),
                importance_options=_importance_options(
                    form.get("importance", "3")
                ),
                source_options=_options(
                    SOURCES, str(form.get("source", "developer_confirmed"))
                ),
                status_options=_options(STATUSES, "active"),
                content=_esc(form.get("content", "")),
                submit_label="Save memory",
                claim_fields=claim_form_fields(),
                extra="",
            )
            return HTMLResponse(
                _base("New memory", body, error=str(exc), user=user),
                status_code=400,
            )

    async def memories_show(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            mem = db.require_memory_access(user, memory_id)
        except KeyError:
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">Memory not found.</div>', user=user),
                status_code=404,
            )
        except ForbiddenError as exc:
            return HTMLResponse(
                _base("Forbidden", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user),
                status_code=403,
            )
        d = mem.to_dict()
        emb_status = d.get("embedding_status") or "—"
        emb_model = d.get("embedding_model") or "—"
        emb_ver = d.get("embedding_version") or "—"
        evaluation_block = ""
        links_block = ""
        try:
            from central_brain.intelligence.evaluation import MemoryEvaluator

            ev = MemoryEvaluator(db).evaluate(mem.id, user=user)
            stale_badge = (
                '<span class="mem-pill mem-pill-warn"><i class="fas fa-clock" aria-hidden="true"></i> Stale</span>'
                if ev.is_stale
                else '<span class="mem-pill mem-pill-ok"><i class="fas fa-check-circle" aria-hidden="true"></i> Fresh</span>'
            )
            conflict_badge = (
                '<span class="mem-pill mem-pill-danger"><i class="fas fa-exclamation-triangle" aria-hidden="true"></i> Conflicts</span>'
                if ev.has_conflicts
                else '<span class="mem-pill mem-pill-muted">No conflicts</span>'
            )
            bars = (
                _pct_bar("Freshness", ev.freshness)
                + _pct_bar("Consistency", ev.consistency)
                + _pct_bar("Usage", ev.usage)
            )
            graph_link = (
                f'<a class="btn btn-sm btn-outline-primary" '
                f'href="/cognitive?project={quote(mem.project)}&amp;focus={_esc(mem.id)}">'
                f'<i class="fas fa-project-diagram me-1" aria-hidden="true"></i>Open in graph</a>'
            )
            reasons = _esc("; ".join(ev.reasons[:3])) if ev.reasons else "—"
            evaluation_block = f"""
<div class="card mem-card mb-4">
  <div class="card-header py-3 d-flex justify-content-between align-items-center flex-wrap gap-2">
    <h2 class="h6 m-0 font-weight-bold text-primary">
      <i class="fas fa-chart-bar me-1" aria-hidden="true"></i> Evaluation
    </h2>
    {graph_link}
  </div>
  <div class="card-body">
    <div class="mem-show-meta mb-3">{stale_badge} {conflict_badge}
      <span class="mem-pill mem-pill-primary">Authority {_esc(ev.authority)}</span>
    </div>
    <div class="mem-eval-grid">
      <div>
        <div class="mem-section-label">Scores</div>
        <dl class="mem-dl" style="margin-top:0">
          <dt>Importance</dt><dd>{_esc(ev.importance)}</dd>
          <dt>Confidence</dt><dd>{_esc(ev.confidence)}</dd>
          <dt>Authority</dt><dd>{_esc(ev.authority)}</dd>
          <dt>Freshness</dt><dd>{_esc(ev.freshness)}</dd>
          <dt>Consistency</dt><dd>{_esc(ev.consistency)}</dd>
          <dt>Usage</dt><dd>{_esc(ev.usage)}</dd>
        </dl>
      </div>
      <div>
        <div class="mem-section-label">Signals</div>
        {bars}
      </div>
    </div>
    <p class="small text-muted mt-3 mb-0"><strong>Notes:</strong> {reasons}</p>
  </div>
</div>"""
        except Exception:
            evaluation_block = ""
        try:
            links = db.list_memory_links(memory_id=mem.id, user=user, limit=30)
            if links:
                rows_html: list[str] = []
                for link in links:
                    outgoing = int(link.from_memory_id) == int(mem.id)
                    other_id = link.to_memory_id if outgoing else link.from_memory_id
                    direction = "Outgoing" if outgoing else "Incoming"
                    arrow_icon = "fa-arrow-right" if outgoing else "fa-arrow-left"
                    rel = str(link.relationship or "related_to")
                    rel_class = f"mem-rel-type-{_esc(rel)}"
                    snippet = ""
                    try:
                        other = db.get(int(other_id))
                        if other is not None:
                            snippet = (other.content or "")[:180]
                    except Exception:
                        snippet = ""
                    snippet_html = (
                        f'<p class="mem-rel-snippet">{_esc(snippet)}</p>'
                        if snippet
                        else '<p class="mem-rel-snippet text-muted mb-0">No preview available.</p>'
                    )
                    rows_html.append(
                        f"""
<a class="mem-rel-item" href="/memories/{_esc(other_id)}" target="_blank" rel="noopener noreferrer"
   title="Open memory #{_esc(other_id)} in a new tab">
  <span class="mem-rel-dir" title="{_esc(direction)}" aria-hidden="true">
    <i class="fas {_esc(arrow_icon)}"></i>
  </span>
  <div class="mem-rel-body">
    <div class="mem-rel-top">
      <span class="mem-rel-id">#{_esc(other_id)}</span>
      <span class="mem-pill {rel_class}">{_esc(rel)}</span>
      <span class="mem-pill mem-pill-muted">{_esc(direction)}</span>
      <span class="mem-pill mem-pill-muted">conf {_esc(link.confidence)}</span>
    </div>
    {snippet_html}
  </div>
</a>"""
                    )
                links_block = f"""
<div class="card mem-card mb-4">
  <div class="card-header py-3 d-flex justify-content-between align-items-center flex-wrap gap-2">
    <h2 class="h6 m-0 font-weight-bold text-primary">
      <i class="fas fa-project-diagram me-1" aria-hidden="true"></i> Relationships
    </h2>
    <span class="mem-pill mem-pill-muted">{_esc(len(links))} link{'s' if len(links) != 1 else ''}</span>
  </div>
  <div class="card-body">
    <p class="small text-muted mb-3">How this memory connects to others in the same project.</p>
    {''.join(rows_html)}
  </div>
</div>"""
            else:
                links_block = """
<div class="card mem-card mb-4">
  <div class="card-header py-3">
    <h2 class="h6 m-0 font-weight-bold text-primary">
      <i class="fas fa-project-diagram me-1" aria-hidden="true"></i> Relationships
    </h2>
  </div>
  <div class="card-body">
    <div class="mem-rel-empty">
      <div class="mb-2"><i class="fas fa-link" aria-hidden="true"></i></div>
      No relationships yet for this memory.
    </div>
  </div>
</div>"""
        except Exception:
            links_block = ""
        try:
            from central_brain.intelligence import auto_claims

            auto_queued = auto_claims.maybe_enqueue_on_view(db, mem.id)
        except Exception:
            auto_queued = False
        claim_html = claim_block(mem, auto_queued=auto_queued)
        try:
            conflicts_html = conflicts_block(db, mem, user)
        except Exception:
            conflicts_html = ""
        try:
            history_html = history_block(db, mem, user)
        except Exception:
            history_html = ""
        verif = mem.verification_status or "unverified"
        claim_pills = (
            f'<span class="mem-pill {"mem-pill-ok" if verif == "verified" else "mem-pill-danger" if verif == "disputed" else "mem-pill-muted"}">{_esc(verif)}</span>'
            f'<span class="mem-pill mem-pill-muted">{_esc(mem.stability)}</span>'
            + (f'<span class="mem-pill mem-pill-info">scope: {_esc(mem.scope)}</span>' if mem.scope else "")
            + (
                f'<span class="mem-pill mem-pill-warn">valid until {_esc(mem.valid_until)}</span>'
                if mem.valid_until
                else ""
            )
        )
        feedback_block = f"""
<div class="card mem-card mb-4">
  <div class="card-header py-3">
    <h2 class="h6 m-0 font-weight-bold text-primary">
      <i class="fas fa-comment-dots me-1" aria-hidden="true"></i> Feedback
    </h2>
  </div>
  <div class="card-body">
    <p class="small text-muted mb-3">
      Mark whether this memory helped. If you mark <strong>incorrect</strong> or <strong>outdated</strong>
      and add a correction, a draft is created for review — the live memory is not changed automatically.
    </p>
    <form method="post" action="/memories/{_esc(mem.id)}/feedback" class="row g-3 align-items-end">
      <div class="col-md-3">
        <label class="form-label" for="feedback">Feedback</label>
        <select class="form-select" id="feedback" name="feedback" required>
          <option value="useful">useful</option>
          <option value="not_useful">not_useful</option>
          <option value="incorrect">incorrect</option>
          <option value="outdated">outdated</option>
          <option value="irrelevant">irrelevant</option>
        </select>
      </div>
      <div class="col-md-6">
        <label class="form-label" for="reason">Reason / correction</label>
        <input class="form-control" id="reason" name="reason" maxlength="500" placeholder="Optional">
      </div>
      <div class="col-md-3">
        <button class="btn btn-primary w-100" type="submit">
          <i class="fas fa-paper-plane me-1" aria-hidden="true"></i> Submit
        </button>
      </div>
    </form>
  </div>
</div>"""
        gates = _caps(user).gates(mem.project)
        claim_html = apply_gates(claim_html, gates)
        conflicts_html = apply_gates(conflicts_html, gates)
        if not gates["memory.write"]:
            feedback_block = ""
        body = _render(
            "memories_show.html",
            gates=gates,
            id=_esc(d["id"]),
            project=_esc(d["project"]),
            category=_esc(d["category"]),
            content=_esc(d["content"]),
            importance=_esc(d["importance"]),
            confidence=_esc(d["confidence"]),
            source=_esc(d["source"]),
            status=_esc(d["status"]),
            created_at=_esc(d["created_at"]),
            updated_at=_esc(d["updated_at"]),
            superseded_by=_esc(d["superseded_by"] or "—"),
            embedding_status=_esc(emb_status),
            embedding_model=_esc(emb_model),
            embedding_version=_esc(emb_ver),
            evaluation_block=evaluation_block,
            links_block=_source_block(mem) + links_block + _promote_block(user, mem),
            feedback_block=feedback_block,
            claim_pills=claim_pills,
            claim_block=claim_html,
            conflicts_block=conflicts_html,
            history_block=history_html,
        )
        return HTMLResponse(
            _base(
                f"Memory {d['id']}",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def memories_edit_get(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            mem = db.require_memory_access(user, memory_id)
        except (KeyError, ForbiddenError) as exc:
            code = 404 if isinstance(exc, KeyError) else 403
            return HTMLResponse(
                _base("Error", f'<div class="alert alert-danger">{_esc(exc)}</div>', user=user),
                status_code=code,
            )
        d = mem.to_dict()
        body = _render(
            "memories_form.html",
            heading=f"Edit memory #{d['id']}",
            form_action=f"/memories/{d['id']}/update",
            project_field=(
                f'<div class="mb-3"><label class="form-label">Project</label>'
                f'<input class="form-control" value="{_esc(d["project"])}" disabled />'
                f'<div class="form-text">Project cannot be changed; supersede or create new.</div></div>'
            ),
            category_options=_options(CATEGORIES, d["category"]),
            importance_options=_importance_options(d["importance"]),
            source_options=_options(SOURCES, d["source"]),
            status_options=_options(STATUSES, d["status"]),
            content=_esc(d["content"]),
            submit_label="Update memory",
            claim_fields=claim_form_fields(mem, edit=True),
            extra="",
        )
        return HTMLResponse(_base(f"Edit {d['id']}", body, user=user))

    async def memories_update(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        form = await request.form()
        try:
            existing = db.require_memory_access(user, memory_id)
            db.update(
                memory_id,
                content=str(form.get("content", "")),
                importance=str(form.get("importance", "")),
                status=str(form.get("status", "")),
                user=user,
                **claim_kwargs_from_form(form, existing),
            )
            return RedirectResponse(
                f"/memories/{memory_id}?message=" + quote("Updated"),
                status_code=303,
            )
        except (ValidationError, ForbiddenError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/memories/{memory_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def memories_supersede(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        form = await request.form()
        try:
            result = db.supersede(
                memory_id,
                str(form.get("replacement_content", "")),
                user=user,
                reason=str(form.get("reason", "") or ""),
            )
            new_id = result["new"]["id"]
            return RedirectResponse(
                f"/memories/{new_id}?message=" + quote(f"Superseded #{memory_id}"),
                status_code=303,
            )
        except (ValidationError, ForbiddenError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/memories/{memory_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def memories_delete(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            db.delete(memory_id, user=user)
        except KeyError:
            return RedirectResponse(
                "/memories?error=" + quote("Memory not found"), status_code=303
            )
        except ForbiddenError as exc:
            return RedirectResponse(
                "/memories?error=" + quote(str(exc)), status_code=303
            )
        return RedirectResponse(
            "/memories?message=" + quote(f"Deleted #{memory_id}"),
            status_code=303,
        )

    async def search_page(request: Request) -> Response:
        user = _require_user(request)
        query = request.query_params.get("q", "").strip()
        project = request.query_params.get("project", "").strip()
        category = request.query_params.get("category", "").strip()
        search_type = request.query_params.get("type", "memories").strip() or "memories"
        mode = request.query_params.get("mode", "hybrid").strip() or "hybrid"
        if search_type not in ("memories", "modules"):
            search_type = "memories"
        if mode not in ("keyword", "semantic", "hybrid"):
            mode = "hybrid"
        error = ""
        rows = (
            '<div class="alert alert-secondary">'
            "Search active memories (keyword / semantic / hybrid) or modules (FTS).</div>"
        )
        if query:
            try:
                if search_type == "modules":
                    from central_brain.web.ui_modules import _module_table

                    modules = db.search_modules(
                        query, project=project, category=category, user=user
                    )
                    rows = (
                        _module_table(modules)
                        if modules
                        else '<div class="alert alert-secondary">No results.</div>'
                    )
                else:
                    from central_brain.search_log import search_with_confidence

                    memories, low_hits, confidence = search_with_confidence(
                        db,
                        query=query,
                        project=project,
                        category=category,
                        user=user,
                        mode=mode,
                        source="ui",
                    )
                    if memories:
                        rows = _memory_table(memories, _caps(user))
                    elif confidence.confident:
                        rows = '<div class="alert alert-secondary">No results.</div>'
                    else:
                        rows = (
                            '<div class="alert alert-warning" role="status">'
                            "<strong>No confident match &mdash; I don't know.</strong> "
                            "Nothing in the memories answers this well enough. "
                            f'<span class="small text-muted">({_esc(confidence.reason)})</span></div>'
                        )
                        if low_hits:
                            rows += (
                                '<p class="small text-muted mb-1">Low-confidence hits '
                                "(not answers; shown for reference only):</p>"
                                '<div class="opacity-75">' + _memory_table(low_hits, _caps(user)) + "</div>"
                            )
            except (ValidationError, ForbiddenError) as exc:
                error = str(exc)
                rows = ""
        type_opts = (
            f'<option value="memories"'
            f'{" selected" if search_type == "memories" else ""}>memories</option>'
            f'<option value="modules"'
            f'{" selected" if search_type == "modules" else ""}>modules</option>'
        )
        mode_opts = "".join(
            f'<option value="{m}"{" selected" if mode == m else ""}>{m}</option>'
            for m in ("hybrid", "keyword", "semantic")
        )
        cat_source = CATEGORIES if search_type == "memories" else MODULE_CATEGORIES
        body = _render(
            "search.html",
            q=_esc(query),
            type_options=type_opts,
            mode_options=mode_opts,
            project_field=_project_field(
                user, db, project, allow_empty=True, required=False
            ),
            category_options=_options(cat_source, category),
            rows=rows,
        )
        return HTMLResponse(_base("Search", body, error=error, user=user))

    # --- Search stats (admin) ---

    async def search_stats_get(request: Request) -> Response:
        try:
            admin = _require_stats(request, db)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        project = (request.query_params.get("project") or "").strip()
        days_raw = (request.query_params.get("days") or "7").strip()
        try:
            days = int(days_raw)
        except ValueError:
            days = 7
        if days not in (7, 30, 90):
            days = 7
        stats = db.search_stats(days=days, project=project)
        llm_stats = db.llm_usage_stats(days=days, project=project)

        zero_rate = stats.get("zero_hit_rate")
        zero_label = (
            f"{zero_rate * 100:.1f}%" if zero_rate is not None else "—"
        )
        stats_cards = f"""
<div class="row g-3 mb-4">
  <div class="col">
    <div class="card border-left-primary shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-primary text-uppercase mb-1">Total searches</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('total_searches', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-warning shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-warning text-uppercase mb-1">Zero-hit rate</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(zero_label)}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-info shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-info text-uppercase mb-1">Avg latency</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('avg_latency_ms', 0))} ms</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-success shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-success text-uppercase mb-1">Unique users</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('unique_users', 0))}</div>
      </div>
    </div>
  </div>
</div>"""

        purpose_bits = llm_stats.get("by_purpose") or {}
        if purpose_bits:
            purpose_rows = "".join(
                "<tr>"
                f"<td><code>{_esc(p)}</code></td>"
                f"<td>{_esc(v.get('calls', 0))}</td>"
                f"<td>{_esc(v.get('tokens', 0))}</td>"
                "</tr>"
                for p, v in purpose_bits.items()
            )
            purpose_table = (
                '<div class="table-responsive"><table class="table table-sm mb-0">'
                "<thead><tr><th>Purpose</th><th>Calls</th><th>Tokens</th></tr></thead>"
                f"<tbody>{purpose_rows}</tbody></table></div>"
            )
        else:
            purpose_table = '<p class="text-muted mb-0 small">No AI calls in this range.</p>'

        llm_cards = f"""
<div class="row g-3 mb-4">
  <div class="col">
    <div class="card border-left-primary shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-primary text-uppercase mb-1">AI calls</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(llm_stats.get('total_calls', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-info shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-info text-uppercase mb-1">Total tokens</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(llm_stats.get('total_tokens', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-secondary shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-secondary text-uppercase mb-1">Prompt / completion</div>
        <div class="h5 mb-0 font-weight-bold text-gray-800">
          {_esc(llm_stats.get('prompt_tokens', 0))} / {_esc(llm_stats.get('completion_tokens', 0))}
        </div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-warning shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-warning text-uppercase mb-1">Failed / avg ms</div>
        <div class="h5 mb-0 font-weight-bold text-gray-800">
          {_esc(llm_stats.get('failed_calls', 0))} / {_esc(llm_stats.get('avg_latency_ms', 0))}
        </div>
      </div>
    </div>
  </div>
</div>
<div class="card shadow mb-4">
  <div class="card-header py-3"><h6 class="m-0 font-weight-bold text-primary">Tokens by purpose</h6></div>
  <div class="card-body">{purpose_table}</div>
</div>"""

        days_options = "".join(
            f'<option value="{d}"{" selected" if d == days else ""}>Last {d} days</option>'
            for d in (7, 30, 90)
        )
        body = _render(
            "search_stats.html",
            project_field=(
                _project_field(admin, db, project, allow_empty=True, required=False)
                if admin.is_org_admin
                else _project_field(admin, db, project, names=_caps(admin).admin_projects)
            ),
            days_options=days_options,
            days=days,
            project=project,
            stats_cards=stats_cards,
            llm_cards=llm_cards,
            stats_data_json=_json_for_script(stats),
            filter_days=_json_for_script(days),
            filter_project=_json_for_script(project),
        )
        return HTMLResponse(_base("Search stats", body, user=admin))

    async def api_admin_search_stats(request: Request) -> Response:
        try:
            _require_stats(request, db)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        project = (request.query_params.get("project") or "").strip()
        days_raw = (request.query_params.get("days") or "7").strip()
        try:
            days = int(days_raw)
        except ValueError:
            days = 7
        days = max(1, min(days, 365))
        stats = db.search_stats(days=days, project=project)
        llm_stats = db.llm_usage_stats(days=days, project=project)
        return JSONResponse({"stats": stats, "llm_usage": llm_stats})

    # --- Reprocess (super_admin) ---

    def _reprocess_error(exc: Exception) -> Response:
        if isinstance(exc, ForbiddenError):
            return JSONResponse({"error": str(exc)}, status_code=403)
        if isinstance(exc, reprocess_jobs.JobConflictError):
            return JSONResponse({"error": str(exc)}, status_code=409)
        if isinstance(exc, KeyError):
            return JSONResponse({"error": str(exc).strip("'\"")}, status_code=404)
        return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_admin_reprocess_list(request: Request) -> Response:
        try:
            admin = _require_super(request)
            qp = request.query_params
            jobs = reprocess_jobs.list_jobs(
                db,
                project=(qp.get("project") or "").strip(),
                limit=_dt_int(qp, "limit", 20),
                user=admin,
            )
            return JSONResponse(
                {
                    "jobs": jobs,
                    "steps": list(reprocess_jobs.STEPS),
                    "default_steps": list(reprocess_jobs.DEFAULT_STEPS),
                }
            )
        except (ForbiddenError, ValidationError, ValueError) as exc:
            return _reprocess_error(exc)

    async def api_admin_reprocess_create(request: Request) -> Response:
        try:
            admin = _require_super(request)
            try:
                payload = await request.json()
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                raise ValidationError("JSON object body required")
            job = reprocess_jobs.submit(
                db,
                str(payload.get("project") or ""),
                payload.get("steps"),
                dry_run=bool(payload.get("dry_run", False)),
                user=admin,
                background=True,
            )
            return JSONResponse({"job": job}, status_code=202)
        except (ForbiddenError, ValidationError, ValueError) as exc:
            return _reprocess_error(exc)

    async def api_admin_reprocess_get(request: Request) -> Response:
        try:
            admin = _require_super(request)
            job = reprocess_jobs.get_job(db, int(request.path_params["job_id"]), user=admin)
            return JSONResponse({"job": job})
        except (ForbiddenError, KeyError, ValidationError) as exc:
            return _reprocess_error(exc)

    async def api_admin_reprocess_cancel(request: Request) -> Response:
        try:
            admin = _require_super(request)
            job = reprocess_jobs.request_cancel(
                db, int(request.path_params["job_id"]), user=admin
            )
            return JSONResponse({"job": job})
        except (ForbiddenError, KeyError, ValidationError) as exc:
            return _reprocess_error(exc)

    async def api_admin_reprocess_resume(request: Request) -> Response:
        try:
            admin = _require_super(request)
            job_id = int(request.path_params["job_id"])
            job = reprocess_jobs.prepare_resume(db, job_id, user=admin)
            reprocess_jobs.start_background(db, job_id)
            return JSONResponse({"job": job}, status_code=202)
        except (ForbiddenError, KeyError, ValidationError) as exc:
            return _reprocess_error(exc)

    def _admin_dt_days_project(qp: Any) -> tuple[int, str]:
        project = (qp.get("project") or "").strip()
        try:
            days = int(qp.get("days") or 7)
        except (TypeError, ValueError):
            days = 7
        days = max(1, min(days, 365))
        return days, project

    async def api_admin_search_logs_datatable(request: Request) -> Response:
        try:
            _require_stats(request, db)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        qp = request.query_params
        draw = _dt_int(qp, "draw", 1)
        start = max(0, _dt_int(qp, "start", 0))
        length = _dt_int(qp, "length", 25)
        if length < 0:
            length = 25
        length = max(1, min(length, 100))
        days, project = _admin_dt_days_project(qp)
        q = (qp.get("search[value]") or qp.get("q") or "").strip()
        col_idx = _dt_int(qp, "order[0][column]", 0)
        col_data = (qp.get(f"columns[{col_idx}][data]") or "").strip().lower()
        allowed = {
            "id",
            "created_at",
            "project",
            "mode",
            "hit_count",
            "latency_ms",
            "source",
            "username",
            "query",
        }
        order_by = col_data if col_data in allowed else "created_at"
        order_dir = (qp.get("order[0][dir]") or "desc").strip().lower()
        try:
            records_total = db.count_search_logs(days=days, project=project, q="")
            records_filtered = db.count_search_logs(days=days, project=project, q=q)
            rows = db.list_search_logs(
                days=days,
                project=project,
                limit=length,
                offset=start,
                q=q,
                order_by=order_by,
                order_dir=order_dir,
            )
            data = [
                {
                    "created_at": r.get("created_at") or "",
                    "username": _esc(r.get("username") or "—"),
                    "project": _esc(r.get("project") or "(all)"),
                    "mode": _esc(r.get("mode") or ""),
                    "query": _esc(r.get("query") or ""),
                    "hit_count": r.get("hit_count", 0),
                    "latency_ms": r.get("latency_ms", 0),
                    "source": _esc(r.get("source") or ""),
                    "error": _esc(r.get("error") or ""),
                }
                for r in rows
            ]
            return JSONResponse(
                {
                    "draw": draw,
                    "recordsTotal": records_total,
                    "recordsFiltered": records_filtered,
                    "data": data,
                }
            )
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_admin_top_queries_datatable(request: Request) -> Response:
        try:
            _require_stats(request, db)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        qp = request.query_params
        draw = _dt_int(qp, "draw", 1)
        start = max(0, _dt_int(qp, "start", 0))
        length = _dt_int(qp, "length", 25)
        if length < 0:
            length = 25
        length = max(1, min(length, 100))
        days, project = _admin_dt_days_project(qp)
        q = (qp.get("search[value]") or qp.get("q") or "").strip()
        col_idx = _dt_int(qp, "order[0][column]", 1)
        col_data = (qp.get(f"columns[{col_idx}][data]") or "").strip().lower()
        allowed = {"query", "count", "avg_hits", "last_seen"}
        order_by = col_data if col_data in allowed else "count"
        order_dir = (qp.get("order[0][dir]") or "desc").strip().lower()
        try:
            records_total = db.count_top_queries(days=days, project=project, q="")
            records_filtered = db.count_top_queries(days=days, project=project, q=q)
            rows = db.list_top_queries(
                days=days,
                project=project,
                limit=length,
                offset=start,
                q=q,
                order_by=order_by,
                order_dir=order_dir,
            )
            data = [
                {
                    "query": _esc(r.get("query") or ""),
                    "count": r.get("count", 0),
                    "avg_hits": r.get("avg_hits", 0),
                    "last_seen": r.get("last_seen") or "",
                }
                for r in rows
            ]
            return JSONResponse(
                {
                    "draw": draw,
                    "recordsTotal": records_total,
                    "recordsFiltered": records_filtered,
                    "data": data,
                }
            )
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_admin_llm_usage_datatable(request: Request) -> Response:
        try:
            _require_stats(request, db)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        qp = request.query_params
        draw = _dt_int(qp, "draw", 1)
        start = max(0, _dt_int(qp, "start", 0))
        length = _dt_int(qp, "length", 25)
        if length < 0:
            length = 25
        length = max(1, min(length, 100))
        days, project = _admin_dt_days_project(qp)
        q = (qp.get("search[value]") or qp.get("q") or "").strip()
        col_idx = _dt_int(qp, "order[0][column]", 0)
        col_data = (qp.get(f"columns[{col_idx}][data]") or "").strip().lower()
        allowed = {
            "created_at",
            "purpose",
            "model",
            "project",
            "username",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "latency_ms",
            "ok",
        }
        order_by = col_data if col_data in allowed else "created_at"
        order_dir = (qp.get("order[0][dir]") or "desc").strip().lower()
        try:
            records_total = db.count_llm_usage_logs(days=days, project=project, q="")
            records_filtered = db.count_llm_usage_logs(
                days=days, project=project, q=q
            )
            rows = db.list_llm_usage_logs(
                days=days,
                project=project,
                limit=length,
                offset=start,
                q=q,
                order_by=order_by,
                order_dir=order_dir,
            )
            data = []
            for r in rows:
                est = " ~" if r.get("estimated") else ""
                ok_badge = (
                    '<span class="badge text-bg-success">ok</span>'
                    if r.get("ok")
                    else '<span class="badge text-bg-danger">fail</span>'
                )
                data.append(
                    {
                        "created_at": r.get("created_at") or "",
                        "purpose": _esc(r.get("purpose") or ""),
                        "model": _esc(r.get("model") or ""),
                        "project": _esc(r.get("project") or "(all)"),
                        "username": _esc(r.get("username") or "—"),
                        "prompt_tokens": r.get("prompt_tokens", 0),
                        "completion_tokens": r.get("completion_tokens", 0),
                        "total_tokens": f"{r.get('total_tokens', 0)}{est}",
                        "latency_ms": r.get("latency_ms", 0),
                        "ok": ok_badge,
                        "error": _esc(r.get("error") or ""),
                    }
                )
            return JSONResponse(
                {
                    "draw": draw,
                    "recordsTotal": records_total,
                    "recordsFiltered": records_filtered,
                    "data": data,
                }
            )
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # --- Users CRUD (admin) ---

    def _users_table(role_filter: str = "") -> str:
        users = db.list_users()
        if role_filter:
            users = [u for u in users if u["role"] == role_filter]
        if not users:
            return '<div class="alert alert-secondary">No users.</div>'
        token_state = {t["id"]: t["state"] for t in db.list_token_status()}
        state_badge = {
            "active": "text-bg-success",
            "expired": "text-bg-danger",
            "revoked": "text-bg-dark",
            "disabled": "text-bg-secondary",
        }
        parts = [
            '<div class="table-responsive"><table class="table table-striped table-hover align-middle">'
            "<thead><tr>"
            "<th>ID</th><th>Username</th><th>Display name</th><th>Email</th>"
            "<th>Role</th><th>Status</th><th>Token</th><th>Project roles</th><th></th>"
            "</tr></thead><tbody>"
        ]
        for u in users:
            if u["role"] == "super_admin":
                projects = '<span class="text-muted small">all projects</span>'
            else:
                scopes = db.user_project_scopes(int(u["id"]))
                projects = (
                    " ".join(
                        f'<span class="badge text-bg-light border me-1">{_esc(p)} · '
                        f"{_esc(_SCOPE_LABELS.get(sc, sc))}</span>"
                        for p, sc in scopes.items()
                    )
                    or "—"
                )
            st = token_state.get(u["id"], "active")
            parts.append(
                "<tr>"
                f"<td>{_esc(u['id'])}</td>"
                f"<td>{_esc(u['username'])}</td>"
                f"<td>{_esc(u['display_name'] or '—')}</td>"
                f"<td>{_esc(u['email'] or '—')}</td>"
                f"<td>{_esc(_ROLE_LABELS.get(u['role'], u['role']))}</td>"
                f"<td><span class=\"badge text-bg-secondary\">{_esc(u['status'])}</span></td>"
                f'<td><span class="badge {state_badge.get(st, "text-bg-secondary")}">{_esc(st)}</span></td>'
                f"<td>{projects}</td>"
                f'<td><a class="btn btn-sm btn-outline-primary" href="/users/{_esc(u["id"])}">Open</a></td>'
                "</tr>"
            )
        parts.append("</tbody></table></div>")
        return "".join(parts)

    _ROLE_LABELS = {
        "super_admin": "Owner (super_admin)",
        "admin": "Org admin",
        "user": "Member",
        "service": "Bot / service",
    }
    _SCOPE_LABELS = {"read": "Viewer", "write": "Editor", "admin": "Project admin"}

    def _role_select(actor: User, current: str = "user", name: str = "role") -> str:
        roles = ["user", "service", "admin"] + (["super_admin"] if actor.is_super_admin else [])
        opts = "".join(
            f'<option value="{r}"{" selected" if r == current else ""}>{_esc(_ROLE_LABELS[r])}</option>'
            for r in roles
        )
        return (
            f'<div class="mb-3"><label class="form-label" for="{name}">Global role</label>'
            f'<select id="{name}" name="{name}" class="form-select">{opts}</select>'
            '<div class="form-text">Members and bots get access only through project roles. '
            "Bots use API/MCP only, max Editor, token expires in 90 days.</div></div>"
        )

    def _scope_select(current: str = "admin", name: str = "scope") -> str:
        opts = "".join(
            f'<option value="{k}"{" selected" if k == current else ""}>{v}</option>'
            for k, v in _SCOPE_LABELS.items()
        )
        return (
            f'<label class="form-label" for="{name}">Project role</label>'
            f'<select id="{name}" name="{name}" class="form-select">{opts}</select>'
        )

    def _forbidden_html(actor: User | None, message: str) -> Response:
        return HTMLResponse(
            _base("Forbidden", f'<div class="alert alert-danger">{_esc(message)}</div>', user=actor),
            status_code=403,
        )

    def _managed_target(actor: User, user_id: int) -> User:
        target = db.get_user_by_id(user_id)
        if target is None:
            raise KeyError("User not found")
        db.assert_can_manage_user(actor, target)
        return target

    async def users_index(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        role_filter = (request.query_params.get("role") or "").strip()
        if role_filter not in _ROLE_LABELS:
            role_filter = ""
        role_opts = '<option value="">All roles</option>' + "".join(
            f'<option value="{r}"{" selected" if r == role_filter else ""}>{_esc(lbl)}</option>'
            for r, lbl in _ROLE_LABELS.items()
        )
        body = _render(
            "users_index.html", rows=_users_table(role_filter), role_options=role_opts
        )
        return HTMLResponse(
            _base(
                "Users",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=admin,
            )
        )

    async def users_new_get(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        _new_role = request.query_params.get("role", "user")
        if _new_role not in ("user", "service", "admin"):
            _new_role = "user"
        body = _render(
            "users_form.html",
            heading="Create bot" if _new_role == "service" else "Create user",
            form_action="/users/new",
            username_field=(
                '<div class="mb-3"><label for="username" class="form-label">Username</label>'
                '<input id="username" name="username" type="text" class="form-control" required /></div>'
            ),
            display_name="",
            email="",
            notes="",
            projects_field=(
                _role_select(admin, _new_role)
                + _project_multiselect(admin, db, label="Initial projects")
                + '<div class="mb-3">'
                + _scope_select("write" if _new_role == "service" else "admin", name="project_scope")
                + "</div>"
            ),
            submit_label="Create user &amp; token",
            extra="",
        )
        return HTMLResponse(_base("Create user", body, user=admin))

    async def users_new_post(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        form = await request.form()
        projects = [
            p.strip()
            for p in form.getlist("projects")
            if str(p).strip()
        ]
        if not projects:
            # fallback if browser sent a single value
            raw = str(form.get("projects", "")).strip()
            if raw:
                projects = [x.strip() for x in raw.split(",") if x.strip()]
        role = str(form.get("role", "user") or "user").strip().lower()
        if role == "super_admin" and not admin.is_super_admin:
            return _forbidden_html(admin, "Only a super_admin can create a super_admin.")
        try:
            user, token = db.create_user(
                username=str(form.get("username", "")),
                role=role,
                projects=projects,
                display_name=str(form.get("display_name", "")),
                email=str(form.get("email", "")),
                notes=str(form.get("notes", "")),
                project_scope=str(form.get("project_scope", "admin") or "admin"),
                actor=admin,
            )
        except (ValidationError, ValueError) as exc:
            return RedirectResponse(
                "/users/new?error=" + quote(str(exc)), status_code=303
            )
        body = _render(
            "token_once.html",
            username=_esc(user.username),
            token=_esc(token),
        )
        return HTMLResponse(
            _base(
                "User token",
                body,
                message="Copy this token now — it will not be shown again.",
                user=admin,
            ),
            headers=NO_STORE_HEADERS,
        )

    async def users_show(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        user_id = int(request.path_params["user_id"])
        target = db.get_user_by_id(user_id)
        if target is None:
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">User not found.</div>', user=admin),
                status_code=404,
            )
        try:
            db.assert_can_manage_user(admin, target)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        scopes = db.user_project_scopes(target.id)
        projects = list(scopes)
        projects_html = (
            "<ul class=\"mb-2\">"
            + "".join(
                f"<li>{_esc(p)} — {_esc(_SCOPE_LABELS.get(sc, sc))}</li>" for p, sc in scopes.items()
            )
            + "</ul>"
            if projects
            else "<p class=\"text-muted\">No projects assigned.</p>"
        )
        all_names = [str(p["name"]) for p in db.list_projects(admin)]
        assign_options = [n for n in all_names if n not in projects] or all_names
        assign_field = _project_field(
            admin,
            db,
            names=assign_options,
            name="project",
            label="Assign project",
            required=True,
        )
        unassign_field = (
            _project_field(
                admin,
                db,
                names=projects,
                name="project",
                label="Unassign project",
                required=True,
            )
            if projects
            else '<div class="alert alert-secondary mb-0">Nothing to unassign.</div>'
        )
        extra = f"""
<div class="card shadow-sm mb-3">
  <div class="card-body">
    <h2 class="h5">Projects</h2>
    {projects_html}
    <form method="post" action="/users/{target.id}/assign" class="row g-2 align-items-end mb-2">
      <div class="col-md-5">{assign_field}</div>
      <div class="col-md-3">{_scope_select("write" if target.is_service else "admin")}</div>
      <div class="col-md-3"><button class="btn btn-outline-primary w-100" type="submit">Assign / change role</button></div>
    </form>
    <form method="post" action="/users/{target.id}/unassign" class="row g-2 align-items-end">
      <div class="col-md-6">{unassign_field}</div>
      <div class="col-md-3"><button class="btn btn-outline-secondary w-100" type="submit"{"" if projects else " disabled"}>Unassign</button></div>
    </form>
  </div>
</div>
<div class="card shadow-sm mb-3">
  <div class="card-body d-flex gap-2 flex-wrap">
    <form method="post" action="/users/{target.id}/regen">
      <button class="btn btn-warning" type="submit">Regenerate token</button>
    </form>
    <form method="post" action="/users/{target.id}/revoke"
          onsubmit="return confirm('Revoke this token now? The user cannot sign in until a new token is generated.');">
      <button class="btn btn-outline-warning" type="submit">Revoke token</button>
    </form>
    <form method="post" action="/users/{target.id}/status">
      <input type="hidden" name="status" value="{"active" if target.status == "disabled" else "disabled"}" />
      <button class="btn btn-outline-danger" type="submit">
        {"Enable" if target.status == "disabled" else "Disable"} user
      </button>
    </form>
  </div>
</div>
"""
        extra += f"""
<div class="card shadow-sm mb-3">
  <div class="card-body">
    <h2 class="h5">Global role</h2>
    <form method="post" action="/users/{target.id}/role" class="row g-2 align-items-end">
      <div class="col-md-6">{_role_select(admin, target.role)}</div>
      <div class="col-md-3"><button class="btn btn-outline-primary w-100" type="submit">Change role</button></div>
    </form>
  </div>
</div>
"""
        body = _render(
            "users_form.html",
            heading=f"User {_esc(target.username)}",
            form_action=f"/users/{target.id}/update",
            username_field=(
                f'<div class="mb-3"><label class="form-label">Username</label>'
                f'<input class="form-control" value="{_esc(target.username)}" disabled />'
                f'<div class="form-text">Role: {_esc(_ROLE_LABELS.get(target.role, target.role))} · Status: {_esc(target.status)}</div></div>'
            ),
            display_name=_esc(target.display_name),
            email=_esc(target.email),
            notes=_esc(target.notes),
            projects_field="",
            submit_label="Save profile",
            extra=extra,
        )
        return HTMLResponse(
            _base(
                target.username,
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=admin,
            )
        )

    async def users_update(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        user_id = int(request.path_params["user_id"])
        try:
            _managed_target(admin, user_id)
        except KeyError:
            return RedirectResponse("/users?error=" + quote("User not found"), status_code=303)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        form = await request.form()
        try:
            db.update_user_profile(
                user_id,
                display_name=str(form.get("display_name", "")),
                email=str(form.get("email", "")),
                notes=str(form.get("notes", "")),
            )
            return RedirectResponse(
                f"/users/{user_id}?message=" + quote("Profile updated"),
                status_code=303,
            )
        except (ValidationError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/users/{user_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def users_assign(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        user_id = int(request.path_params["user_id"])
        try:
            _managed_target(admin, user_id)
        except KeyError:
            return RedirectResponse("/users?error=" + quote("User not found"), status_code=303)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        form = await request.form()
        try:
            db.assign_project(
                user_id,
                str(form.get("project", "")),
                str(form.get("scope", "admin") or "admin"),
                actor=admin,
            )
            return RedirectResponse(
                f"/users/{user_id}?message=" + quote("Project assigned"),
                status_code=303,
            )
        except (ValidationError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/users/{user_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def users_unassign(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        user_id = int(request.path_params["user_id"])
        try:
            _managed_target(admin, user_id)
        except KeyError:
            return RedirectResponse("/users?error=" + quote("User not found"), status_code=303)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        form = await request.form()
        try:
            db.unassign_project(user_id, str(form.get("project", "")), actor=admin)
            return RedirectResponse(
                f"/users/{user_id}?message=" + quote("Project unassigned"),
                status_code=303,
            )
        except (ValidationError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/users/{user_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def users_regen(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        user_id = int(request.path_params["user_id"])
        try:
            _managed_target(admin, user_id)
        except KeyError:
            return RedirectResponse("/users?error=" + quote("User not found"), status_code=303)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        try:
            target = db.get_user_by_id(user_id)
            if target is None:
                raise KeyError("User not found")
            token = db.regenerate_token(user_id)
        except (KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/users/{user_id}?error=" + quote(str(exc)), status_code=303
            )
        body = _render(
            "token_once.html",
            username=_esc(target.username),
            token=_esc(token),
        )
        return HTMLResponse(
            _base(
                "Regenerated token",
                body,
                message="Old token is invalid. Copy the new token now.",
                user=admin,
            ),
            headers=NO_STORE_HEADERS,
        )

    async def users_status(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        user_id = int(request.path_params["user_id"])
        try:
            _managed_target(admin, user_id)
        except KeyError:
            return RedirectResponse("/users?error=" + quote("User not found"), status_code=303)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        form = await request.form()
        try:
            updated = db.set_user_status(user_id, str(form.get("status", "disabled")))
            return RedirectResponse(
                f"/users/{user_id}?message="
                + quote(f"{updated.username} is now {updated.status}"),
                status_code=303,
            )
        except (KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/users/{user_id}?error=" + quote(str(exc)), status_code=303
            )

    async def users_role(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return _forbidden_html(None, "Admin only.")
        user_id = int(request.path_params["user_id"])
        form = await request.form()
        try:
            updated = db.set_user_role(user_id, str(form.get("role", "")), actor=admin)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        except (KeyError, ValueError) as exc:
            return RedirectResponse(f"/users/{user_id}?error=" + quote(str(exc)), status_code=303)
        return RedirectResponse(
            f"/users/{user_id}?message="
            + quote(f"{updated.username} is now {_ROLE_LABELS.get(updated.role, updated.role)}"),
            status_code=303,
        )

    async def users_revoke(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return _forbidden_html(None, "Admin only.")
        user_id = int(request.path_params["user_id"])
        form = await request.form()
        back = "/admin/tokens" if form.get("next") == "/admin/tokens" else f"/users/{user_id}"
        try:
            target = _managed_target(admin, user_id)
            if target.id == admin.id:
                raise ValueError("Use Regenerate token for your own account")
            db.revoke_token(user_id)
        except ForbiddenError as exc:
            return _forbidden_html(admin, str(exc))
        except (KeyError, ValueError) as exc:
            return RedirectResponse(back + "?error=" + quote(str(exc)), status_code=303)
        return RedirectResponse(back + "?message=" + quote("Token revoked"), status_code=303)

    # --- Projects CRUD ---

    def _projects_table(user: User) -> str:
        # Org admins manage every project's membership, so list them all
        # (names and counts only; data access still follows project roles).
        projects = db.list_projects(None if user.is_org_admin else user)
        caps = _caps(user)
        if not projects:
            return '<div class="alert alert-secondary">No projects.</div>'
        parts = [
            '<div class="table-responsive"><table class="table table-striped table-hover align-middle">'
            "<thead><tr>"
            "<th>ID</th><th>Name</th><th>Description</th><th>Your role</th><th>Memories</th><th>Users</th><th></th>"
            "</tr></thead><tbody>"
        ]
        for p in projects:
            desc = (p["description"] or "—")[:80]
            reprocess_btn = (
                '<button type="button" class="btn btn-sm btn-outline-warning ms-1 js-reprocess" '
                f'data-project="{_esc(p["name"])}">Reprocess</button>'
                if user.is_super_admin
                else ""
            )
            parts.append(
                "<tr>"
                f"<td>{_esc(p['id'])}</td>"
                f"<td><strong>{_esc(p['name'])}</strong></td>"
                f"<td>{_esc(desc)}</td>"
                f"<td><span class=\"badge text-bg-light border\">{_esc(caps.project_label(p['name']) if not user.is_super_admin else 'Owner')}</span></td>"
                f"<td>{_esc(p['memory_count'])}</td>"
                f"<td>{_esc(p['user_count'])}</td>"
                f'<td class="text-nowrap"><a class="btn btn-sm btn-outline-primary" href="/projects/{_esc(p["id"])}">Open</a>'
                f"{reprocess_btn}</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
        return "".join(parts)

    def _source_block(mem: Any) -> str:
        """Phase 11.3: "From <connector>: <file> (fetched <date>)"."""
        try:
            rows = db.memory_source_info(int(mem.id))
        except Exception:  # noqa: BLE001 - optional block
            return ""
        if not rows:
            return ""
        lines = "".join(
            f'<li>From {_esc(r["kind"])} connector <strong>{_esc(r["connector"])}</strong>: '
            f'{_esc(r["title"])} <span class="text-muted">(fetched {_esc(r["fetched_at"][:10])}'
            f'{", deleted at source" if r["status"] == "deleted" else ""})</span></li>'
            for r in rows
        )
        return f'<div class="card mem-card mb-4 cb-source"><div class="card-body small"><ul class="mb-0">{lines}</ul></div></div>'

    def _promote_block(user: User, mem: Any) -> str:
        """Phase 11.1: "Promote to…" — spaces where the user is Editor or above."""
        try:
            if mem.status != "active":
                return ""
            if user.is_super_admin:
                targets = [str(p["name"]) for p in db.list_projects(None)]
            else:
                targets = [
                    p for p, sc in db.effective_project_scopes(user).items()
                    if sc in ("write", "admin")
                ]
            targets = sorted((t for t in targets if t != mem.project), key=str.lower)
            if not targets:
                return ""
            opts = "".join(f'<option value="{_esc(t)}">{_esc(t)}</option>' for t in targets)
            return f"""
<div class="card mem-card mb-4 cb-promote">
  <div class="card-body">
    <h2 class="h6 font-weight-bold text-primary"><i class="fas fa-share-square me-1" aria-hidden="true"></i>Promote to another space</h2>
    <p class="small text-muted mb-2">Copies this memory into the chosen space with a link back here. This memory stays.</p>
    <form method="post" action="/memories/{_esc(mem.id)}/promote" class="d-flex gap-2 flex-wrap">
      <select name="target" class="form-select form-select-sm" style="max-width:20rem" aria-label="Target space" required>{opts}</select>
      <button class="btn btn-sm btn-outline-primary" type="submit">Promote</button>
    </form>
  </div>
</div>"""
        except Exception:  # noqa: BLE001 - optional block
            return ""

    def _space_block(user: User, project: Any) -> str:
        """Phase 11.1: space kind + team grants on the project page."""
        try:
            from central_brain.web.ui_teams import KIND_LABELS, space_kind_badge

            grants = db.list_team_grants(project=project.name)
            g_html = ", ".join(
                f'<a href="/teams/{_esc(g["team"])}">{_esc(g["team"])}</a> '
                f'({_esc(_SCOPE_LABELS.get(g["scope"], g["scope"]))})'
                for g in grants
            ) or "none"
            form = ""
            if user.is_org_admin:
                opts = "".join(
                    f'<option value="{k}"{" selected" if k == project.kind else ""}>{_esc(v)}</option>'
                    for k, v in KIND_LABELS.items()
                )
                form = (
                    f'<form method="post" action="/projects/{project.id}/kind" class="d-inline-flex gap-1 ms-2">'
                    f'<select name="kind" class="form-select form-select-sm" aria-label="Space kind">{opts}</select>'
                    '<button class="btn btn-sm btn-outline-primary" type="submit">Set</button></form>'
                )
            return (
                '<p class="small text-muted mb-2 cb-space">Space: '
                f"{space_kind_badge(project.kind)}{form} · Team grants: {g_html}</p>"
            )
        except Exception:  # noqa: BLE001 - optional block
            return ""

    def _can_manage_project(actor: User, project_name: str) -> bool:
        """Org admins, and project admins of this project (not bots)."""
        if actor.is_org_admin:
            return True
        if actor.is_service:
            return False
        return db.project_scope(actor, project_name) == "admin"

    def _can_touch_member(actor: User, target_role: str) -> bool:
        """super_admins have every project implicitly; org admins are managed by
        org admins; project admins manage members and bots only."""
        if target_role == "super_admin":
            return False
        if actor.is_org_admin:
            return True
        return target_role in ("user", "service")

    async def projects_index(request: Request) -> Response:
        user = _require_user(request)
        new_button = (
            '<div><button type="button" class="btn btn-outline-warning me-2 js-reprocess" '
            'data-project="">Reprocess all projects</button>'
            '<a href="/projects/new" class="btn btn-primary">New project</a></div>'
            if user.is_super_admin
            else (
                '<div><a href="/projects/new" class="btn btn-primary">New project</a></div>'
                if user.is_org_admin
                else ""
            )
        )
        body = _render(
            "projects_index.html",
            new_button=new_button,
            rows=_projects_table(user),
            reprocess_panel=(
                _render("reprocess_panel.html") if user.is_super_admin else ""
            ),
        )
        return HTMLResponse(
            _base(
                "Projects",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def projects_new_get(request: Request) -> Response:
        try:
            admin = _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        body = _render(
            "projects_form.html",
            heading="New project",
            form_action="/projects/new",
            name_field=(
                '<div class="mb-3"><label for="name" class="form-label">Name</label>'
                '<input id="name" name="name" type="text" class="form-control" required /></div>'
            ),
            description="",
            notes="",
            submit_label="Create project",
            extra="",
        )
        return HTMLResponse(_base("New project", body, user=admin))

    async def projects_new_post(request: Request) -> Response:
        try:
            _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        form = await request.form()
        try:
            project = db.create_project(
                name=str(form.get("name", "")),
                description=str(form.get("description", "")),
                notes=str(form.get("notes", "")),
            )
            return RedirectResponse(
                f"/projects/{project.id}?message=" + quote("Created"),
                status_code=303,
            )
        except (ValidationError, ValueError) as exc:
            return RedirectResponse(
                "/projects/new?error=" + quote(str(exc)), status_code=303
            )

    async def projects_show(request: Request) -> Response:
        user = _require_user(request)
        project_id = int(request.path_params["project_id"])
        project = db.get_project(project_id)
        if project is None:
            return HTMLResponse(
                _base("Not found", '<div class="alert alert-warning">Project not found.</div>', user=user),
                status_code=404,
            )
        if not user.is_org_admin and not db.can_access_project(user, project.name):
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Forbidden: project not assigned</div>', user=user),
                status_code=403,
            )
        can_manage = _can_manage_project(user, project.name)
        members = db.list_project_members(project.name)
        if members:
            rows = []
            for m in members:
                actions = ""
                if can_manage and _can_touch_member(user, str(m["role"])):
                    scope_opts = "".join(
                        f'<option value="{k}"{" selected" if k == m["scope"] else ""}>{v}</option>'
                        for k, v in _SCOPE_LABELS.items()
                    )
                    actions = (
                        f'<form method="post" action="/projects/{project.id}/assign-user" class="d-inline-flex gap-1">'
                        f'<input type="hidden" name="username" value="{_esc(m["username"])}" />'
                        f'<select name="scope" class="form-select form-select-sm">{scope_opts}</select>'
                        '<button class="btn btn-sm btn-outline-primary" type="submit">Set</button></form> '
                        f'<form method="post" action="/projects/{project.id}/members/remove" class="d-inline">'
                        f'<input type="hidden" name="username" value="{_esc(m["username"])}" />'
                        '<button class="btn btn-sm btn-outline-danger" type="submit">Remove</button></form>'
                    )
                rows.append(
                    f"<tr><td>{_esc(m['username'])}</td><td>{_esc(m.get('display_name') or '—')}</td>"
                    f"<td>{_esc(_ROLE_LABELS.get(str(m['role']), m['role']))}</td>"
                    f"<td>{_esc(_SCOPE_LABELS.get(str(m['scope']), m['scope']))}</td><td>{actions}</td></tr>"
                )
            members_html = (
                '<div class="table-responsive"><table class="table table-sm align-middle">'
                "<thead><tr><th>User</th><th>Name</th><th>Global role</th><th>Project role</th><th></th></tr></thead>"
                "<tbody>" + "".join(rows) + "</tbody></table></div>"
            )
        else:
            members_html = "<p class=\"text-muted\">No users assigned.</p>"

        my_scope = _caps(user).scope(project.name)
        role_here = (
            _SCOPE_LABELS.get(my_scope or "", "No project role")
            if not user.is_super_admin
            else "Owner (all projects)"
        )
        pq = quote(project.name)
        admin_tools = ""
        if can_manage:
            admin_tools = f"""
<div class="card shadow-sm mb-3 cb-project-admin-tools">
  <div class="card-body d-flex flex-wrap align-items-center gap-2">
    <h2 class="h6 mb-0 me-2"><i class="fas fa-user-shield me-1" aria-hidden="true"></i>Project admin</h2>
    <a class="btn btn-sm btn-outline-primary" href="/audit?project={pq}">Audit log</a>
    <a class="btn btn-sm btn-outline-primary" href="/admin/search-stats?project={pq}">Search stats</a>
    <a class="btn btn-sm btn-outline-primary" href="/eval?project={pq}">Eval lab</a>
    <a class="btn btn-sm btn-outline-secondary" href="/memories?project={pq}">Memories</a>
  </div>
</div>
"""
        extra = _space_block(user, project) + f"""
<p class="small text-muted mb-2">Your role here: <span class="badge text-bg-light border cb-project-role">{_esc(role_here)}</span></p>
{admin_tools}
<div class="card shadow-sm mb-3">
  <div class="card-body">
    <h2 class="h5">Members</h2>
    {members_html}
  </div>
</div>
"""
        if can_manage:
            user_opts = "".join(
                f'<option value="{_esc(u["username"])}">{_esc(u["username"])} '
                f'({_esc(_ROLE_LABELS.get(u["role"], u["role"]))})</option>'
                for u in db.list_users()
                if _can_touch_member(user, str(u["role"])) and u["status"] == "active"
            )
            extra += f"""
<div class="card shadow-sm mb-3">
  <div class="card-body">
    <h2 class="h5">Assign user</h2>
    <form method="post" action="/projects/{project.id}/assign-user" class="row g-2 align-items-end">
      <div class="col-md-6">
        <label class="form-label" for="username">Username</label>
        <select id="username" name="username" class="form-select" required>
          <option value="">Select user</option>
          {user_opts}
        </select>
      </div>
      <div class="col-md-3">{_scope_select("write")}</div>
      <div class="col-md-3"><button class="btn btn-outline-primary w-100" type="submit">Add member</button></div>
    </form>
  </div>
</div>
"""
            if user.is_org_admin:
                extra += f"""
<div class="card shadow-sm border-danger mb-3">
  <div class="card-body">
    <h2 class="h5 text-danger">Delete project</h2>
    <p class="small text-muted">Blocked if any memories still use this project name.</p>
    <form method="post" action="/projects/{project.id}/delete"
          onsubmit="return confirm('Delete project {_esc(project.name)}?');">
      <button type="submit" class="btn btn-outline-danger">Delete</button>
    </form>
  </div>
</div>
"""
            name_field = (
                f'<div class="mb-3"><label for="name" class="form-label">Name</label>'
                f'<input id="name" name="name" type="text" class="form-control" '
                f'value="{_esc(project.name)}" required />'
                f'<div class="form-text">Renaming updates memories and assignments.</div></div>'
            )
            form_action = f"/projects/{project.id}/update"
            submit_label = "Save project"
            heading = f"Edit {_esc(project.name)}"
        else:
            name_field = (
                f'<div class="mb-3"><label class="form-label">Name</label>'
                f'<input class="form-control" value="{_esc(project.name)}" disabled /></div>'
            )
            form_action = f"/projects/{project.id}"
            submit_label = "Read only"
            heading = _esc(project.name)
            # Hide submit for non-admin by replacing form - use read-only card instead
            body = f"""
<div class="d-flex justify-content-between align-items-center mb-3">
  <h1 class="h3 mb-0">{_esc(project.name)}</h1>
  <a href="/projects" class="btn btn-outline-secondary btn-sm">Back</a>
</div>
<div class="card shadow-sm mb-3"><div class="card-body">
  <p><strong>Description</strong></p>
  <p style="white-space:pre-wrap">{_esc(project.description) or "—"}</p>
  <p><strong>Notes</strong></p>
  <p style="white-space:pre-wrap">{_esc(project.notes) or "—"}</p>
</div></div>
{extra}
"""
            return HTMLResponse(
                _base(
                    project.name,
                    body,
                    message=request.query_params.get("message", ""),
                    error=request.query_params.get("error", ""),
                    user=user,
                )
            )

        body = _render(
            "projects_form.html",
            heading=heading,
            form_action=form_action,
            name_field=name_field,
            description=_esc(project.description),
            notes=_esc(project.notes),
            submit_label=submit_label,
            extra=extra,
        )
        return HTMLResponse(
            _base(
                project.name,
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def projects_update(request: Request) -> Response:
        user = _require_user(request)
        project_id = int(request.path_params["project_id"])
        existing = db.get_project(project_id)
        if existing is None:
            return RedirectResponse("/projects?error=" + quote("Project not found"), status_code=303)
        if not _can_manage_project(user, existing.name):
            return _forbidden_html(user, "Forbidden: project.manage (org admin or project admin)")
        form = await request.form()
        try:
            db.update_project(
                project_id,
                description=str(form.get("description", "")),
                notes=str(form.get("notes", "")),
                new_name=str(form.get("name", "")),
            )
            return RedirectResponse(
                f"/projects/{project_id}?message=" + quote("Updated"),
                status_code=303,
            )
        except (ValidationError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/projects/{project_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def projects_delete(request: Request) -> Response:
        try:
            _require_admin(request)
        except ForbiddenError:
            return HTMLResponse(
                _base("Forbidden", '<div class="alert alert-danger">Admin only.</div>'),
                status_code=403,
            )
        project_id = int(request.path_params["project_id"])
        try:
            db.delete_project(project_id)
            return RedirectResponse(
                "/projects?message=" + quote("Deleted"),
                status_code=303,
            )
        except ValueError as exc:
            return RedirectResponse(
                f"/projects/{project_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    _MEMBER_BACK_ALLOWED = ("/admin/memberships",)

    def _member_back(form: Any, project_id: int) -> str:
        """Where to return after a membership change (whitelisted, no open redirect)."""
        nxt = str(form.get("next", "") or "")
        return nxt if nxt in _MEMBER_BACK_ALLOWED else f"/projects/{project_id}"

    async def projects_assign_user(request: Request) -> Response:
        user = _require_user(request)
        project_id = int(request.path_params["project_id"])
        project = db.get_project(project_id)
        if project is None:
            return RedirectResponse(
                "/projects?error=" + quote("Project not found"), status_code=303
            )
        if not _can_manage_project(user, project.name):
            return _forbidden_html(user, "Forbidden: project.members (org admin or project admin)")
        form = await request.form()
        username = str(form.get("username", "")).strip()
        try:
            target = db.get_user_by_username(username)
            if target is None:
                raise KeyError(f"User '{username}' not found")
            if not _can_touch_member(user, target.role):
                raise ForbiddenError("Forbidden: you cannot change this user's membership")
            db.assign_project(
                target.id,
                project.name,
                str(form.get("scope", "write") or "write"),
                actor=user,
            )
            return RedirectResponse(
                _member_back(form, project_id) + "?message=" + quote(f"Assigned {username}"),
                status_code=303,
            )
        except ForbiddenError as exc:
            return _forbidden_html(user, str(exc))
        except (KeyError, ValidationError, ValueError) as exc:
            return RedirectResponse(
                _member_back(form, project_id) + "?error=" + quote(str(exc)),
                status_code=303,
            )

    async def projects_member_remove(request: Request) -> Response:
        user = _require_user(request)
        project_id = int(request.path_params["project_id"])
        project = db.get_project(project_id)
        if project is None:
            return RedirectResponse("/projects?error=" + quote("Project not found"), status_code=303)
        if not _can_manage_project(user, project.name):
            return _forbidden_html(user, "Forbidden: project.members (org admin or project admin)")
        form = await request.form()
        username = str(form.get("username", "")).strip()
        target = db.get_user_by_username(username)
        if target is None:
            return RedirectResponse(
                _member_back(form, project_id) + "?error=" + quote("User not found"), status_code=303
            )
        if not _can_touch_member(user, target.role):
            return _forbidden_html(user, "Forbidden: you cannot change this user's membership")
        db.unassign_project(target.id, project.name, actor=user)
        return RedirectResponse(
            _member_back(form, project_id) + "?message=" + quote(f"Removed {username}"), status_code=303
        )

    async def api_project_members(request: Request) -> Response:
        user = _require_user(request)
        project = db.get_project(int(request.path_params["project_id"]))
        if project is None:
            return JSONResponse({"error": "Project not found"}, status_code=404)
        if not _can_manage_project(user, project.name):
            return JSONResponse({"error": "Forbidden: project.members"}, status_code=403)
        members = [
            {**m, "project_role": _SCOPE_LABELS.get(str(m["scope"]), m["scope"])}
            for m in db.list_project_members(project.name)
        ]
        return JSONResponse({"project": project.name, "members": members})

    # --- Audit (Phase 8) ---

    def _audit_access(user: User, project: str) -> bool:
        if user.is_org_admin:
            return True
        return bool(project) and _can_manage_project(user, project)

    async def api_audit(request: Request) -> Response:
        user = _require_user(request)
        qp = request.query_params
        project = (qp.get("project") or "").strip()
        if not _audit_access(user, project):
            return JSONResponse(
                {"error": "Forbidden: audit.view (org admin, or project admin with ?project=)"},
                status_code=403,
            )
        try:
            limit = int(qp.get("limit") or 100)
        except ValueError:
            limit = 100
        rows = db.list_audit(
            project=project,
            username=(qp.get("user") or "").strip(),
            action=(qp.get("action") or "").strip(),
            limit=limit,
        )
        return JSONResponse({"items": rows})

    async def audit_get(request: Request) -> Response:
        user = _require_user(request)
        qp = request.query_params
        project = (qp.get("project") or "").strip()
        if not _audit_access(user, project):
            return _forbidden_html(user, "Audit is for org admins, or project admins with ?project=")
        rows = db.list_audit(
            project=project,
            username=(qp.get("user") or "").strip(),
            action=(qp.get("action") or "").strip(),
            limit=200,
        )
        trs = "".join(
            f"<tr><td class=\"text-nowrap\">{_esc(r['at'])}</td><td>{_esc(r['username'])}</td>"
            f"<td><code>{_esc(r['action'])}</code></td><td>{_esc(r['project'])}</td>"
            f"<td>{_esc(r['target_type'])} {_esc(r['target_id'])}</td>"
            f"<td><small>{_esc(r['detail'] if isinstance(r['detail'], str) else json.dumps(r['detail']))}</small></td></tr>"
            for r in rows
        )
        if user.is_org_admin:
            project_input = (
                f'<input class="form-control" name="project" placeholder="project" value="{_esc(project)}" />'
            )
            heading = "Audit log"
        else:
            # Project admins only ever see their own projects' audit.
            project_input = (
                '<select class="form-select" name="project" aria-label="Project">'
                + _options(_caps(user).admin_projects, project)
                + "</select>"
            )
            heading = f"Audit log · {_esc(project)}"
        body = f"""
<div class="d-sm-flex align-items-center justify-content-between mb-3">
  <h1 class="h3 mb-0 text-gray-800">{heading}</h1>
</div>
<form method="get" action="/audit" class="row g-2 mb-3">
  <div class="col-md-3">{project_input}</div>
  <div class="col-md-3"><input class="form-control" name="user" placeholder="username" value="{_esc(qp.get('user') or '')}" /></div>
  <div class="col-md-3"><input class="form-control" name="action" placeholder="action prefix e.g. rbac." value="{_esc(qp.get('action') or '')}" /></div>
  <div class="col-md-2"><button class="btn btn-outline-primary w-100" type="submit">Filter</button></div>
</form>
<div class="table-responsive"><table class="table table-sm table-striped align-middle">
<thead><tr><th>At (UTC)</th><th>User</th><th>Action</th><th>Project</th><th>Target</th><th>Detail</th></tr></thead>
<tbody>{trs or '<tr><td colspan="6" class="text-muted">No entries.</td></tr>'}</tbody></table></div>
"""
        return HTMLResponse(_base("Audit", body, user=user))

    # --- JSON API (unchanged contract, gated) ---


    async def api_context(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()
        focus_query = request.query_params.get("focus_query", "").strip()
        detail = request.query_params.get("detail", "full").strip() or "full"
        try:
            from starlette.concurrency import run_in_threadpool

            from central_brain.intelligence.context_pack import build_context_base
            from central_brain.intelligence.enrich import enrich_context_payload
            from central_brain.intelligence.fast_path import use_fast_path

            def _work() -> dict:
                memories = db.context(project, user=user, focus_query=focus_query)
                base, packed_memories = build_context_base(project, memories, detail=detail)
                return enrich_context_payload(
                    db,
                    packed_memories,
                    user,
                    base=base,
                    focus_query=focus_query,
                    fast=use_fast_path(user),
                )

            # Phase 11.0: off the event loop so one slow call never stalls other clients.
            payload = await run_in_threadpool(_work)
            return JSONResponse(payload)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_cognitive_graph(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()
        try:
            limit = int(request.query_params.get("limit", "150"))
        except ValueError:
            limit = 150
        try:
            payload = db.project_memory_graph(project, user=user, limit_nodes=limit)
            return JSONResponse(payload)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValidationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_search(request: Request) -> Response:
        user = _require_user(request)
        try:
            from starlette.concurrency import run_in_threadpool

            from central_brain.intelligence.abstention import apply_to_payload
            from central_brain.intelligence.enrich import enrich_search_payload
            from central_brain.intelligence.fast_path import use_fast_path
            from central_brain.search_log import search_with_confidence

            mode = request.query_params.get("mode", "hybrid")
            query = request.query_params.get("q", "")
            project = request.query_params.get("project", "")
            category = request.query_params.get("category", "")
            limit = int(request.query_params.get("limit", "10"))

            def _work() -> dict:
                memories, low_hits, confidence = search_with_confidence(
                    db,
                    query=query,
                    project=project,
                    category=category,
                    limit=limit,
                    user=user,
                    mode=mode,
                    source="api",
                )
                base = {"memories": [m.to_dict() for m in memories], "mode": mode or "hybrid"}
                apply_to_payload(base, low_hits, confidence)
                return enrich_search_payload(
                    db,
                    memories,
                    user,
                    project=project,
                    query=query,
                    base=base,
                    fast=use_fast_path(user),
                )

            # Phase 11.0: off the event loop so one slow search never stalls other clients.
            payload = await run_in_threadpool(_work)
            return JSONResponse(payload)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_tasks(request: Request) -> Response:
        """Phase 13.4: GET lists your tasks; POST {kind, project, params} starts one (returns a handle)."""
        user = _require_user(request)
        from central_brain.runtime import tasks as _tasks

        try:
            if request.method == "POST":
                payload = await request.json()
                params = payload.get("params")
                out = _tasks.start(db, str(payload.get("kind", "")), user=user, project=str(payload.get("project", "")),
                                   params=params if isinstance(params, dict) else None)
                return JSONResponse(out, status_code=202)
            q = request.query_params
            return JSONResponse({"tasks": _tasks.list_tasks(db, user=user, project=q.get("project", ""),
                                                            status=q.get("status", ""),
                                                            limit=int(q.get("limit", "20") or 20)),
                                 "kinds": {k.name: k.description for k in _tasks.KINDS.values()}})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_task(request: Request) -> Response:
        user = _require_user(request)
        from central_brain.runtime import tasks as _tasks

        try:
            tid = int(request.path_params["task_id"])
            if request.method == "POST":
                return JSONResponse(_tasks.cancel(db, tid, user=user))
            return JSONResponse(_tasks.get(db, tid, user=user))
        except (KeyError, ValueError):
            return JSONResponse({"error": "task not found"}, status_code=404)

    async def api_admission_check(request: Request) -> Response:
        """Phase 13.3: dry-run the Memory Firewall (nothing is saved)."""
        user = _require_user(request)
        try:
            from central_brain.intelligence import firewall

            payload = await request.json()
            ev = payload.get("evidence")
            adm = firewall.admit(db, project=str(payload.get("project", "")), category=str(payload.get("category", "")),
                                 content=str(payload.get("content", "")),
                                 source=str(payload.get("source", "ai_inferred")), user=user,
                                 scope=str(payload.get("scope", "") or ""), evidence=ev if isinstance(ev, list) else None)
            return JSONResponse(adm.to_dict())
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_save(request: Request) -> Response:
        user = _require_user(request)
        try:
            import os

            payload = await request.json()
            from central_brain.intelligence import firewall

            fw = firewall.gate(db, project=str(payload.get("project", "")), category=str(payload.get("category", "")),
                               content=str(payload.get("content", "")), importance=payload.get("importance", 3),
                               source=str(payload.get("source", "ai_inferred")), user=user, surface="api")
            if fw["action"] == "reject":
                return JSONResponse({"error": fw["message"], "firewall": fw["firewall"]}, status_code=422)
            if fw["action"] == "draft":
                return JSONResponse(fw["result"], status_code=202)
            if db.bot_must_draft(user, str(payload.get("project", ""))):
                from central_brain.intelligence.memory import MemoryIntelligence

                decision = MemoryIntelligence(db).propose(
                    project=str(payload.get("project", "")),
                    category=str(payload.get("category", "")),
                    content=str(payload.get("content", "")),
                    importance=payload.get("importance", 3),
                    source=str(payload.get("source", "ai_inferred")),
                    user=user,
                )
                body = decision.to_dict()
                body["review_required"] = True
                return JSONResponse(body, status_code=202)
            if (os.environ.get("MEMORY_PROPOSE_ON_SAVE") or "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            ):
                from central_brain.intelligence.memory import MemoryIntelligence

                outcome = MemoryIntelligence(db).propose_with_auto_safe(
                    project=str(payload.get("project", "")),
                    category=str(payload.get("category", "")),
                    content=str(payload.get("content", "")),
                    importance=payload.get("importance", 3),
                    source=str(payload.get("source", "ai_inferred")),
                    user=user,
                )
                return JSONResponse(outcome, status_code=201)
            mem = db.save(
                project=str(payload.get("project", "")),
                category=str(payload.get("category", "")),
                content=str(payload.get("content", "")),
                importance=payload.get("importance", 3),
                source=str(payload.get("source", "ai_inferred")),
                user=user,
            )
            return JSONResponse(mem.to_dict(), status_code=201)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_update(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            payload = await request.json()
            mem = db.update(
                memory_id,
                content=str(payload.get("content", "")),
                importance=payload.get("importance", ""),
                status=str(payload.get("status", "")),
                user=user,
            )
            return JSONResponse(mem.to_dict())
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_supersede(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            payload = await request.json()
            result = db.supersede(
                memory_id,
                str(payload.get("replacement_content", "")),
                user=user,
            )
            return JSONResponse(result)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_delete(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            if not db.delete(memory_id, user=user):
                return JSONResponse(
                    {"error": f"Memory {memory_id} not found"}, status_code=404
                )
            return JSONResponse({"deleted": memory_id})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def memories_analyze_get(request: Request) -> Response:
        user = _require_user(request)
        body = _render(
            "memories_analyze.html",
            project_field=_write_project_field(user, db),
            category_options=_options(CATEGORIES, "decision"),
            importance_options=_importance_options(3),
            source_options=_options(SOURCES, "ai_inferred"),
            content="",
            reason="",
            decision_block="",
        )
        return HTMLResponse(_base("Analyze memory", body, user=user))

    async def memories_analyze_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        content = str(form.get("content", ""))
        project = str(form.get("project", ""))
        category = str(form.get("category", "decision"))
        importance = form.get("importance", 3)
        source = str(form.get("source", "ai_inferred"))
        reason = str(form.get("reason", ""))
        error = ""
        decision_block = ""
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            outcome = MemoryIntelligence(db).propose_with_auto_safe(
                content=content,
                project=project,
                category=category,
                importance=importance,
                source=source,
                reason=reason,
                user=user,
            )
            d = outcome.get("decision") or {}
            related_rows = ""
            for r in d.get("related_memories") or []:
                related_rows += (
                    f"<tr><td>{_esc(r.get('id'))}</td>"
                    f"<td>{_esc(r.get('similarity'))}</td>"
                    f"<td>{_esc(r.get('source'))}</td>"
                    f"<td>{_esc(r.get('snippet'))}</td></tr>"
                )
            draft_id = outcome.get("draft_id") or d.get("draft_id")
            auto_committed = bool(outcome.get("auto_committed"))
            mem_id = (outcome.get("memory") or {}).get("id")
            if auto_committed and mem_id:
                status_line = (
                    f'<p class="text-success"><strong>Auto-committed</strong> memory '
                    f'<a href="/memories/{_esc(mem_id)}" target="_blank" rel="noopener noreferrer">'
                    f"#{_esc(mem_id)}</a> (auto_safe SAVE)</p>"
                )
                draft_link = (
                    f'<a class="btn btn-success" href="/memories/{_esc(mem_id)}" '
                    f'target="_blank" rel="noopener noreferrer">'
                    f"Open memory #{_esc(mem_id)}</a>"
                )
            else:
                status_line = (
                    f"<p><strong>Draft:</strong> #{_esc(draft_id)} "
                    "(pending — confirm to write memory)</p>"
                )
                draft_link = (
                    f'<a class="btn btn-success" href="/memories/drafts/{_esc(draft_id)}">'
                    f"Review draft #{_esc(draft_id)}</a>"
                    if draft_id
                    else ""
                )
            decision_block = f"""
<div class="card border-info">
  <div class="card-body">
    <h2 class="h5">Proposed: {_esc(d.get('action') or outcome.get('action'))}</h2>
    {status_line}
    <p><strong>Reason:</strong> {_esc(d.get('reason'))}</p>
    <p class="small text-muted">
      llm={_esc(d.get('llm_judged'))} model={_esc(d.get('llm_model'))}
      existing={_esc(d.get('existing_memory_id'))}
      auto_committed={_esc(auto_committed)}
    </p>
    <table class="table table-sm"><thead><tr>
      <th>ID</th><th>Sim</th><th>Source</th><th>Snippet</th>
    </tr></thead><tbody>{related_rows or '<tr><td colspan="4">None</td></tr>'}</tbody></table>
    <div class="mt-3">{draft_link}</div>
  </div>
</div>
"""
        except (ForbiddenError, ValidationError, ValueError, KeyError) as exc:
            error = str(exc)

        body = _render(
            "memories_analyze.html",
            project_field=_write_project_field(user, db, project),
            category_options=_options(CATEGORIES, category),
            importance_options=_importance_options(int(importance or 3)),
            source_options=_options(SOURCES, source),
            content=_esc(content),
            reason=_esc(reason),
            decision_block=decision_block,
        )
        return HTMLResponse(_base("Analyze memory", body, error=error, user=user))

    async def memories_drafts_index(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()
        status = request.query_params.get("status", "pending").strip() or "pending"
        error = ""
        rows = ""
        try:
            drafts = db.list_memory_drafts(user, project=project, status=status)
            for d in drafts:
                rows += (
                    f"<tr><td>{_esc(d.id)}</td><td>{_esc(d.project)}</td>"
                    f"<td>{_esc(d.action)}</td><td>{_esc(d.status)}</td>"
                    f"<td>{_esc(d.llm_model or '')}</td><td>{_esc(d.created_at)}</td>"
                    f'<td><a href="/memories/drafts/{d.id}">Open</a></td></tr>'
                )
            if not rows:
                rows = '<tr><td colspan="7">No drafts</td></tr>'
        except (ForbiddenError, ValidationError) as exc:
            error = str(exc)
            rows = ""
        status_opts = (
            f'<option value="pending"{" selected" if status == "pending" else ""}>pending</option>'
            f'<option value="confirmed"{" selected" if status == "confirmed" else ""}>confirmed</option>'
            f'<option value="rejected"{" selected" if status == "rejected" else ""}>rejected</option>'
            f'<option value="all"{" selected" if status == "all" else ""}>all</option>'
        )
        body = _render(
            "memories_drafts_index.html",
            project_field=_project_field(
                user, db, project, allow_empty=True, required=False, label="Project"
            ),
            status_options=status_opts,
            rows=rows,
        )
        return HTMLResponse(_base("Drafts", body, error=error, user=user))

    async def memories_drafts_show(request: Request) -> Response:
        user = _require_user(request)
        draft_id = int(request.path_params["draft_id"])
        try:
            draft = db.get_memory_draft(draft_id, user=user)
            if draft is None:
                return RedirectResponse(
                    "/memories/drafts?error=" + quote("Draft not found"), status_code=303
                )
            d = draft.to_dict()
            related_rows = ""
            for r in d.get("related_memories") or []:
                related_rows += (
                    f"<tr><td>{_esc(r.get('id'))}</td>"
                    f"<td>{_esc(r.get('similarity'))}</td>"
                    f"<td>{_esc(r.get('source'))}</td>"
                    f"<td>{_esc(r.get('snippet') or r.get('content'))}</td></tr>"
                )
            actions = ""
            if draft.status == "pending" and not _caps(user).can(P.MEMORY_WRITE, draft.project):
                actions = (
                    '<p class="small text-muted cb-draft-locked"><i class="fas fa-lock me-1" '
                    f'aria-hidden="true"></i>Confirming needs Editor on {_esc(draft.project)}.</p>'
                )
            elif draft.status == "pending":
                actions = f"""
<form method="post" action="/memories/drafts/{draft_id}/confirm" class="d-inline me-2">
  <button class="btn btn-success" type="submit">Confirm → memory</button>
</form>
<form method="post" action="/memories/drafts/{draft_id}/reject" class="d-inline"
  onsubmit="return confirm('Reject this draft?');">
  <button class="btn btn-outline-danger" type="submit">Reject</button>
</form>
"""
            body = _render(
                "memories_drafts_show.html",
                id=str(draft.id),
                status=_esc(draft.status),
                action=_esc(draft.action),
                project=_esc(draft.project),
                category=_esc(draft.category),
                importance=_esc(draft.importance),
                source=_esc(draft.source),
                llm_model=_esc(draft.llm_model or ""),
                existing_memory_id=_esc(draft.existing_memory_id or ""),
                content=_esc(draft.content),
                decision_reason=_esc(draft.decision_reason),
                related_rows=related_rows or '<tr><td colspan="4">None</td></tr>',
                actions=actions,
            )
            return HTMLResponse(_base(f"Draft #{draft_id}", body, user=user))
        except ForbiddenError as exc:
            return RedirectResponse(
                "/memories/drafts?error=" + quote(str(exc)), status_code=303
            )

    async def memories_drafts_confirm(request: Request) -> Response:
        user = _require_user(request)
        draft_id = int(request.path_params["draft_id"])
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            result = MemoryIntelligence(db).confirm_draft(draft_id, user=user)
            mem = result.get("memory")
            mid = None
            if isinstance(mem, dict):
                mid = mem.get("id") or (mem.get("new") or {}).get("id")
            if mid:
                return RedirectResponse(
                    f"/memories/{mid}?message=" + quote(f"Confirmed draft #{draft_id}"),
                    status_code=303,
                )
            return RedirectResponse(
                f"/memories/drafts/{draft_id}?message="
                + quote(f"Confirmed ({result.get('action')})"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/memories/drafts/{draft_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def memories_drafts_reject(request: Request) -> Response:
        user = _require_user(request)
        draft_id = int(request.path_params["draft_id"])
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            MemoryIntelligence(db).reject_draft(draft_id, user=user)
            return RedirectResponse(
                "/memories/drafts?message=" + quote(f"Rejected draft #{draft_id}"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, KeyError, ValueError) as exc:
            return RedirectResponse(
                f"/memories/drafts/{draft_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def memories_conversation(request: Request) -> Response:
        user = _require_user(request)
        from central_brain.intelligence.ingest_policy import policy_snapshot

        policy = policy_snapshot()
        project = (request.query_params.get("project") or "").strip()
        try:
            pending = db.list_memory_drafts(
                user, project=project, status="pending", limit=50
            )
        except ForbiddenError:
            pending = []
        last = _LAST_INGEST.get(str(user.id), {})
        msg = request.query_params.get("message", "")
        err = request.query_params.get("error", "")
        mon = "ON" if policy["monitoring_enabled"] else "OFF"
        enrich = "ON" if policy.get("auto_enrich") else "OFF"
        reason_search = "ON" if policy.get("auto_reason_on_search") else "OFF"
        body = f"""
<div class="d-sm-flex align-items-center justify-content-between mb-4">
  <h1 class="h3 mb-0 text-gray-800">Conversation Memory</h1>
  <a href="/memories/drafts" class="btn btn-sm btn-primary shadow-sm">Review drafts</a>
</div>
<p class="text-muted mb-4">Paste a short coding chat excerpt to pull out durable facts. Strong new facts may save automatically; updates and replacements wait in Drafts for your review.</p>
<div class="card shadow mb-4">
  <div class="card-header py-3"><h6 class="m-0 font-weight-bold text-primary">Policy status</h6></div>
  <div class="card-body">
  <dl class="row mb-0">
    <dt class="col-sm-4">Conversation Monitoring</dt><dd class="col-sm-8"><strong>{_esc(mon)}</strong></dd>
    <dt class="col-sm-4">Extraction Mode</dt><dd class="col-sm-8">{_esc(policy['extraction_mode'])}</dd>
    <dt class="col-sm-4">Auto Enrich</dt><dd class="col-sm-8"><strong>{_esc(enrich)}</strong></dd>
    <dt class="col-sm-4">Auto Reason on Search</dt><dd class="col-sm-8"><strong>{_esc(reason_search)}</strong></dd>
    <dt class="col-sm-4">Minimum Importance</dt><dd class="col-sm-8">{_esc(policy['min_importance'])}</dd>
    <dt class="col-sm-4">Maximum Candidates</dt><dd class="col-sm-8">{_esc(policy['max_candidates'])}</dd>
    <dt class="col-sm-4">Debounce</dt><dd class="col-sm-8">{_esc(policy['debounce_sec'])} seconds</dd>
    <dt class="col-sm-4">LLM Extract</dt><dd class="col-sm-8">{_esc(policy['extract_use_llm'])}</dd>
    <dt class="col-sm-4">Pending Drafts</dt><dd class="col-sm-8">{_esc(len(pending))}
      <a href="/memories/drafts">Review drafts</a></dd>
  </dl>
  </div>
</div>
<div class="card shadow mb-4">
  <div class="card-header py-3"><h6 class="m-0 font-weight-bold text-primary">Manual ingest</h6></div>
  <div class="card-body">
  <form method="post" action="/memories/conversation/ingest" class="mb-0">
    <div class="mb-3">
      {_write_project_field(user, db, project)}
    </div>
    <div class="mb-3">
      <label class="form-label">Conversation excerpt</label>
      <textarea class="form-control" name="conversation" rows="6" required
        placeholder="Paste a short coding conversation excerpt (not a full transcript)."></textarea>
    </div>
    <div class="mb-3">
      <label class="form-label">Session id (optional, for debounce)</label>
      <input class="form-control" name="session_id" value="">
    </div>
    <button class="btn btn-primary" type="submit">Ingest</button>
    <button class="btn btn-outline-secondary" type="submit" formaction="/memories/conversation/extract">Extract only</button>
  </form>
  </div>
</div>
<div class="card shadow mb-4">
  <div class="card-header py-3"><h6 class="m-0 font-weight-bold text-primary">Last result</h6></div>
  <div class="card-body">
  <pre class="bg-light p-3 border rounded small mb-0">{_esc(json.dumps(last, indent=2) if last else "None yet")}</pre>
  </div>
</div>
"""
        return HTMLResponse(_base("Conversation Memory", body, message=msg, error=err, user=user))

    async def memories_conversation_extract(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            from central_brain.intelligence.graph import run_extract

            result = run_extract(
                db=db,
                user=user,
                project=str(form.get("project") or ""),
                conversation=str(form.get("conversation") or ""),
                source="conversation",
                session_id=str(form.get("session_id") or ""),
            )
            _LAST_INGEST[str(user.id)] = {
                "kind": "extract",
                "project": result.get("project"),
                "candidates": len(result.get("candidates") or []),
                "rejected": len(result.get("rejected_candidates") or []),
                "stop_reason": result.get("stop_reason"),
                "metadata": result.get("metadata"),
            }
            return RedirectResponse(
                "/memories/conversation?project="
                + quote(str(form.get("project") or ""))
                + "&message="
                + quote("Extract complete (no writes)"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError) as exc:
            return RedirectResponse(
                "/memories/conversation?error=" + quote(str(exc)),
                status_code=303,
            )

    async def memories_conversation_ingest(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        try:
            from central_brain.intelligence.graph import run_ingest

            result = run_ingest(
                db=db,
                user=user,
                project=str(form.get("project") or ""),
                conversation=str(form.get("conversation") or ""),
                source="conversation",
                session_id=str(form.get("session_id") or ""),
            )
            _LAST_INGEST[str(user.id)] = {
                "kind": "ingest",
                "project": result.get("project"),
                "drafts": len(result.get("drafts") or []),
                "candidates": len(result.get("candidates") or []),
                "stop_reason": result.get("stop_reason"),
                "metadata": result.get("metadata"),
            }
            return RedirectResponse(
                "/memories/conversation?project="
                + quote(str(form.get("project") or ""))
                + "&message="
                + quote(f"Ingest complete: {len(result.get('drafts') or [])} draft(s)"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError) as exc:
            return RedirectResponse(
                "/memories/conversation?error=" + quote(str(exc)),
                status_code=303,
            )

    async def cognitive_get(request: Request) -> Response:
        user = _require_user(request)
        project = (request.query_params.get("project") or "").strip()
        focus_raw = (request.query_params.get("focus") or "").strip()
        focus_id = ""
        if focus_raw.isdigit():
            focus_id = focus_raw
        stats: dict[str, Any] = {}
        if project:
            try:
                stats = db.project_memory_stats(project, user=user)
            except (ForbiddenError, ValidationError) as exc:
                stats = {"error": str(exc)}
        stored = _LAST_INGEST.get(f"reason:{user.id}")

        if stats and "error" not in stats and stats.get("project"):
            stats_dashboard = f"""
<div class="row g-3 mb-4">
  <div class="col">
    <div class="card border-left-primary shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-primary text-uppercase mb-1">Total</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('total_memories', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-success shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-success text-uppercase mb-1">Active</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('active_memories', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-warning shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-warning text-uppercase mb-1">Superseded</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('superseded_memories', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-danger shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-danger text-uppercase mb-1">Low conf</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('low_confidence_memories', 0))}</div>
      </div>
    </div>
  </div>
  <div class="col">
    <div class="card border-left-info shadow h-100 py-2">
      <div class="card-body py-2">
        <div class="text-xs font-weight-bold text-info text-uppercase mb-1">Relationships</div>
        <div class="h4 mb-0 font-weight-bold text-gray-800">{_esc(stats.get('total_relationships', 0))}</div>
      </div>
    </div>
  </div>
</div>
<div class="row g-3 mb-4">
  <div class="col-md-6 col-xl-3"><div class="card shadow h-100"><div class="card-body">
    <h3 class="h6 text-primary">By category</h3><div class="chart-box"><canvas id="chart-category"></canvas></div>
  </div></div></div>
  <div class="col-md-6 col-xl-3"><div class="card shadow h-100"><div class="card-body">
    <h3 class="h6 text-primary">By importance</h3><div class="chart-box"><canvas id="chart-importance"></canvas></div>
  </div></div></div>
  <div class="col-md-6 col-xl-3"><div class="card shadow h-100"><div class="card-body">
    <h3 class="h6 text-primary">Relationship types</h3><div class="chart-box"><canvas id="chart-relationships"></canvas></div>
  </div></div></div>
  <div class="col-md-6 col-xl-3"><div class="card shadow h-100"><div class="card-body">
    <h3 class="h6 text-primary">Embedding status</h3><div class="chart-box"><canvas id="chart-embedding"></canvas></div>
  </div></div></div>
</div>"""
        elif stats.get("error"):
            stats_dashboard = (
                f'<div class="alert alert-danger">{_esc(stats["error"])}</div>'
            )
        else:
            stats_dashboard = (
                '<p class="text-muted">Select a project to load charts and the graph.</p>'
            )

        if stored and isinstance(stored, dict) and stored.get("answer") is not None:
            supporting = stored.get("supporting") or []
            support_links = (
                ", ".join(
                    f'<a href="/memories/{_esc(i)}" target="_blank" rel="noopener noreferrer">#{_esc(i)}</a>' for i in supporting
                )
                if supporting
                else "—"
            )
            grounded = stored.get("grounded")
            grounded_badge = (
                '<span class="badge text-bg-success">Grounded</span>'
                if grounded
                else '<span class="badge text-bg-warning">Ungrounded</span>'
            )
            reason_block = f"""
<div class="card shadow-sm mb-3"><div class="card-body">
  <div class="mb-2">{grounded_badge}
    <span class="badge text-bg-secondary">Confidence {_esc(stored.get('confidence'))}</span>
  </div>
  <p class="mb-2">{_esc(stored.get('answer'))}</p>
  <p class="small mb-1"><strong>Supporting:</strong> {support_links}</p>
  <p class="small text-muted mb-0">Conflicts: {_esc(json.dumps(stored.get('conflicts')))}</p>
</div></div>"""
        else:
            reason_block = '<p class="text-muted">None yet. Ask a question above.</p>'

        body = _render(
            "cognitive.html",
            project_field_stats=_project_field(
                user, db, project, html_id="cognitive_stats_project"
            ),
            project_field_reason=_project_field(
                user, db, project, html_id="cognitive_reason_project"
            ),
            question="",
            stats_dashboard=stats_dashboard,
            graph_hint="Loading…" if project else "Select a project to load the graph.",
            reason_block=reason_block,
            stats_json=_esc(json.dumps(stats, indent=2) if stats else "Select a project."),
            result_json=_esc(json.dumps(stored, indent=2) if stored else "None yet"),
            stats_data_json=_json_for_script(stats if "error" not in stats else {}),
            project_js=_json_for_script(project or ""),
            focus_js=_json_for_script(int(focus_id) if focus_id else None),
        )
        return HTMLResponse(
            _base(
                "Cognitive",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def cognitive_reason_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        project = str(form.get("project") or "")
        question = str(form.get("question") or "")
        try:
            from central_brain.intelligence.reasoner import run_reason

            result = run_reason(db=db, user=user, project=project, question=question)
            _LAST_INGEST[f"reason:{user.id}"] = {
                "answer": result.get("answer"),
                "grounded": result.get("grounded"),
                "confidence": result.get("confidence"),
                "supporting": [m.get("id") for m in (result.get("supporting_memories") or [])],
                "conflicts": result.get("conflicts"),
                "metadata": result.get("metadata"),
            }
            answer = str(result.get("answer") or "")
            llm_failed = answer.startswith("Unable to complete LLM reasoning")
            if llm_failed:
                return RedirectResponse(
                    "/cognitive?project="
                    + quote(project)
                    + "&error="
                    + quote(answer[:300]),
                    status_code=303,
                )
            return RedirectResponse(
                "/cognitive?project=" + quote(project) + "&message=" + quote("Reasoning complete"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError) as exc:
            return RedirectResponse(
                "/cognitive?project=" + quote(project) + "&error=" + quote(str(exc)),
                status_code=303,
            )

    async def memories_feedback_post(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        form = await request.form()
        try:
            from central_brain.intelligence.feedback import apply_memory_feedback

            result = apply_memory_feedback(
                db,
                memory_id=memory_id,
                feedback=str(form.get("feedback", "")),
                reason=str(form.get("reason", "")),
                correction_content=str(form.get("reason", "")),
                user=user,
            )
            msg = f"Feedback recorded ({result.get('feedback')})"
            if result.get("draft") and result["draft"].get("draft_id"):
                msg += f" · draft #{result['draft']['draft_id']}"
            return RedirectResponse(
                f"/memories/{memory_id}?message=" + quote(msg),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError, KeyError) as exc:
            return RedirectResponse(
                f"/memories/{memory_id}?error=" + quote(str(exc)),
                status_code=303,
            )

    async def learning_get(request: Request) -> Response:
        user = _require_user(request)
        project = request.query_params.get("project", "").strip()
        names = _project_names(user, db)
        if not project and names:
            project = names[0]
        status: dict[str, Any] = {}
        status_json = "{}"
        policies_block = '<p class="text-muted">Select a project.</p>'
        proposals_block = '<p class="text-muted">Select a project.</p>'
        status_dashboard = '<p class="text-muted">Select a project.</p>'
        eval_json = _esc(
            json.dumps(_LAST_INGEST.get(f"learning:{user.id}") or {}, indent=2)
        )
        if project:
            try:
                status = db.learning_status_counts(project, user=user)
                status_json = _esc(json.dumps(status, indent=2))

                def _rate(v: Any) -> str:
                    if v is None:
                        return "—"
                    try:
                        return f"{float(v) * 100:.0f}%"
                    except (TypeError, ValueError):
                        return "—"

                status_dashboard = f"""
<div class="row g-3 mb-4">
  <div class="col">
    <div class="card border-left-primary shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-primary text-uppercase mb-1">Experience events</div>
      <div class="h4 mb-0 text-gray-800">{_esc(status.get('experience_events', 0))}</div>
    </div></div>
  </div>
  <div class="col">
    <div class="card border-left-success shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-success text-uppercase mb-1">Useful rate</div>
      <div class="h4 mb-0 text-gray-800">{_esc(_rate(status.get('useful_memory_rate')))}</div>
    </div></div>
  </div>
  <div class="col">
    <div class="card border-left-info shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-info text-uppercase mb-1">Grounded rate</div>
      <div class="h4 mb-0 text-gray-800">{_esc(_rate(status.get('grounded_answer_rate')))}</div>
    </div></div>
  </div>
  <div class="col">
    <div class="card border-left-warning shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-warning text-uppercase mb-1">Pending</div>
      <div class="h4 mb-0 text-gray-800">{_esc(status.get('pending_proposals', 0))}</div>
    </div></div>
  </div>
  <div class="col">
    <div class="card border-left-success shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-success text-uppercase mb-1">Approved</div>
      <div class="h4 mb-0 text-gray-800">{_esc(status.get('proposals_approved', 0))}</div>
    </div></div>
  </div>
  <div class="col">
    <div class="card border-left-danger shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-danger text-uppercase mb-1">Rejected</div>
      <div class="h4 mb-0 text-gray-800">{_esc(status.get('proposals_rejected', 0))}</div>
    </div></div>
  </div>
  <div class="col">
    <div class="card border-left-primary shadow h-100 py-2"><div class="card-body py-2">
      <div class="text-xs text-primary text-uppercase mb-1">Active policies</div>
      <div class="h4 mb-0 text-gray-800">{_esc(status.get('active_adaptations', 0))}</div>
    </div></div>
  </div>
</div>"""
                policies = [
                    p.to_dict()
                    for p in db.list_active_learning_policies(project, user=user)
                ]
                if policies:
                    cards = []
                    for p in policies:
                        cards.append(
                            f"""
<div class="card shadow-sm mb-2"><div class="card-body py-2">
  <div class="fw-semibold small">{_esc(p.get('policy_type') or p.get('target'))}</div>
  <pre class="small mb-0 bg-light border rounded p-2">{_esc(json.dumps(p, indent=2))}</pre>
</div></div>"""
                        )
                    policies_block = "".join(cards)
                else:
                    policies_block = '<p class="text-muted mb-0">No active policies.</p>'
                props = db.list_learning_proposals(
                    project, status="pending", limit=30, user=user
                )
                if props:
                    cards = []
                    can_approve = _caps(user).can(P.LEARNING_APPROVE, project)
                    for p in props:
                        proposal_actions = (
                            f'''<form method="post" action="/learning/proposals/{_esc(p.id)}/replay" class="d-inline me-1">
      <input type="hidden" name="project" value="{_esc(project)}">
      <button class="btn btn-outline-primary btn-sm" type="submit">Run eval replay</button>
    </form>
    <form method="post" action="/learning/proposals/{_esc(p.id)}/approve" class="d-inline">
      <input type="hidden" name="project" value="{_esc(project)}">
      <button class="btn btn-success btn-sm" type="submit">Approve</button>
    </form>
    <form method="post" action="/learning/proposals/{_esc(p.id)}/reject" class="d-inline ms-1">
      <input type="hidden" name="project" value="{_esc(project)}">
      <button class="btn btn-outline-danger btn-sm" type="submit">Reject</button>
    </form>'''
                            if can_approve
                            else '<p class="small text-muted mb-0 cb-approve-locked"><i class="fas fa-lock me-1" '
                            'aria-hidden="true"></i>Approving needs Project admin.</p>'
                        )
                        cards.append(
                            f"""
<div class="card shadow-sm mb-2">
  <div class="card-body">
    <h3 class="h6">{_esc(p.proposal_type)} · {_esc(p.target)}</h3>
    <p class="small mb-1">Evidence: {_esc(p.evidence_count)} · Confidence: {_esc(p.confidence)}</p>
    <pre class="small bg-light border rounded p-2">current={_esc(json.dumps(p.current_value))}
proposed={_esc(json.dumps(p.proposed_value))}
metrics={_esc(json.dumps({k: v for k, v in (p.metrics or {}).items() if k != "eval_replay"}))}</pre>
    {_replay_html((p.metrics or {}).get("eval_replay"))}
    {proposal_actions}
  </div>
</div>"""
                        )
                    proposals_block = "".join(cards)
                else:
                    proposals_block = '<p class="text-muted">No pending proposals.</p>'
            except (ForbiddenError, ValidationError, ValueError) as exc:
                proposals_block = f'<div class="alert alert-danger">{_esc(exc)}</div>'
                status_dashboard = f'<div class="alert alert-danger">{_esc(exc)}</div>'
                policies_block = ""
        body = _render(
            "learning.html",
            project_field=_project_field(
                user, db, project, html_id="learning_project"
            ),
            status_dashboard=status_dashboard,
            status_json=status_json,
            policies_block=policies_block,
            proposals_block=proposals_block,
            eval_json=eval_json,
            status_data_json=_json_for_script(status),
        )
        return HTMLResponse(
            _base(
                "Learning",
                body,
                message=request.query_params.get("message", ""),
                error=request.query_params.get("error", ""),
                user=user,
            )
        )

    async def learning_evaluate_post(request: Request) -> Response:
        user = _require_user(request)
        form = await request.form()
        project = str(form.get("project", "")).strip()
        try:
            from central_brain.intelligence.learning_graph import run_learning_evaluate

            result = run_learning_evaluate(db=db, user=user, project=project)
            _LAST_INGEST[f"learning:{user.id}"] = result
            return RedirectResponse(
                "/learning?project="
                + quote(project)
                + "&message="
                + quote("Learning evaluation complete"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError) as exc:
            return RedirectResponse(
                "/learning?project=" + quote(project) + "&error=" + quote(str(exc)),
                status_code=303,
            )

    async def learning_proposal_approve(request: Request) -> Response:
        user = _require_user(request)
        proposal_id = int(request.path_params["proposal_id"])
        form = await request.form()
        project = str(form.get("project", "")).strip()
        try:
            from central_brain.intelligence.proposals import approve_learning_proposal

            approve_learning_proposal(db, proposal_id, user=user)
            return RedirectResponse(
                "/learning?project="
                + quote(project)
                + "&message="
                + quote(f"Approved proposal #{proposal_id}"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError, KeyError) as exc:
            return RedirectResponse(
                "/learning?project=" + quote(project) + "&error=" + quote(str(exc)),
                status_code=303,
            )

    async def learning_proposal_replay(request: Request) -> Response:
        """Phase 13.5: eval replay (current vs proposed); attaches the result, activates nothing."""
        user = _require_user(request)
        proposal_id = int(request.path_params["proposal_id"])
        form = await request.form()
        project = str(form.get("project", "")).strip()
        try:
            from central_brain.intelligence.learning_replay import replay

            out = replay(db, proposal_id, user=user)
            msg = (f"Replay for #{proposal_id}: " + ("no regression" if out.get("ok") else
                   "; ".join(out.get("problems") or [out.get("reason", "not ok")])))
            return RedirectResponse("/learning?project=" + quote(project) + "&message=" + quote(msg), status_code=303)
        except (ForbiddenError, ValidationError, ValueError, KeyError) as exc:
            return RedirectResponse("/learning?project=" + quote(project) + "&error=" + quote(str(exc)),
                                    status_code=303)

    async def learning_proposal_reject(request: Request) -> Response:
        user = _require_user(request)
        proposal_id = int(request.path_params["proposal_id"])
        form = await request.form()
        project = str(form.get("project", "")).strip()
        try:
            from central_brain.intelligence.proposals import reject_learning_proposal

            reject_learning_proposal(db, proposal_id, user=user)
            return RedirectResponse(
                "/learning?project="
                + quote(project)
                + "&message="
                + quote(f"Rejected proposal #{proposal_id}"),
                status_code=303,
            )
        except (ForbiddenError, ValidationError, ValueError, KeyError) as exc:
            return RedirectResponse(
                "/learning?project=" + quote(project) + "&error=" + quote(str(exc)),
                status_code=303,
            )

    async def api_memory_feedback(request: Request) -> Response:
        user = _require_user(request)
        try:
            payload = await request.json()
            from central_brain.intelligence.feedback import apply_memory_feedback

            return JSONResponse(
                apply_memory_feedback(
                    db,
                    memory_id=int(payload.get("memory_id") or 0),
                    feedback=str(payload.get("feedback") or ""),
                    reason=str(payload.get("reason") or ""),
                    correction_content=str(payload.get("correction_content") or ""),
                    user=user,
                )
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_evaluate(request: Request) -> Response:
        user = _require_user(request)
        memory_id = int(request.path_params["memory_id"])
        try:
            from central_brain.intelligence.evaluation import MemoryEvaluator

            return JSONResponse(MemoryEvaluator(db).evaluate(memory_id, user=user).to_dict())
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_memory_reason(request: Request) -> Response:
        user = _require_user(request)
        try:
            from central_brain.intelligence.reasoner import run_reason

            payload = await request.json()
            return JSONResponse(
                run_reason(
                    db=db,
                    user=user,
                    project=str(payload.get("project") or ""),
                    question=str(payload.get("question") or ""),
                )
            )
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_extract(request: Request) -> Response:
        user = _require_user(request)
        try:
            from central_brain.intelligence.graph import run_extract

            payload = await request.json()
            result = run_extract(
                db=db,
                user=user,
                project=str(payload.get("project") or ""),
                conversation=str(payload.get("conversation") or ""),
                source=str(payload.get("source") or "conversation"),
                session_id=str(payload.get("session_id") or ""),
            )
            return JSONResponse(result)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_ingest(request: Request) -> Response:
        user = _require_user(request)
        try:
            from central_brain.intelligence.graph import run_ingest

            payload = await request.json()
            result = run_ingest(
                db=db,
                user=user,
                project=str(payload.get("project") or ""),
                conversation=str(payload.get("conversation") or ""),
                source=str(payload.get("source") or "conversation"),
                session_id=str(payload.get("session_id") or ""),
            )
            _LAST_INGEST[str(user.id)] = {
                "kind": "ingest",
                "project": result.get("project"),
                "drafts": len(result.get("drafts") or []),
                "metadata": result.get("metadata"),
            }
            return JSONResponse(result)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_analyze(request: Request) -> Response:
        user = _require_user(request)
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            payload = await request.json()
            outcome = MemoryIntelligence(db).propose_with_auto_safe(
                content=str(payload.get("content", "")),
                project=str(payload.get("project", "")),
                category=str(payload.get("category", "")),
                importance=payload.get("importance", 3),
                source=str(payload.get("source", "ai_inferred")),
                reason=str(payload.get("reason", "")),
                existing_memory_id=payload.get("existing_memory_id") or None,
                user=user,
            )
            return JSONResponse(outcome)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_drafts_list(request: Request) -> Response:
        user = _require_user(request)
        try:
            drafts = db.list_memory_drafts(
                user,
                project=request.query_params.get("project", ""),
                status=request.query_params.get("status", "pending"),
                limit=int(request.query_params.get("limit", "50")),
            )
            return JSONResponse({"drafts": [d.to_dict() for d in drafts]})
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_draft_get(request: Request) -> Response:
        user = _require_user(request)
        draft_id = int(request.path_params["draft_id"])
        try:
            draft = db.get_memory_draft(draft_id, user=user)
            if draft is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            return JSONResponse(draft.to_dict())
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    async def api_memory_draft_confirm(request: Request) -> Response:
        user = _require_user(request)
        draft_id = int(request.path_params["draft_id"])
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            return JSONResponse(MemoryIntelligence(db).confirm_draft(draft_id, user=user))
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_draft_reject(request: Request) -> Response:
        user = _require_user(request)
        draft_id = int(request.path_params["draft_id"])
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            draft = MemoryIntelligence(db).reject_draft(draft_id, user=user)
            return JSONResponse(draft.to_dict())
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_memory_commit(request: Request) -> Response:
        user = _require_user(request)
        try:
            from central_brain.intelligence.memory import MemoryIntelligence

            payload = await request.json()
            result = MemoryIntelligence(db).commit(
                content=str(payload.get("content", "")),
                project=str(payload.get("project", "")),
                category=str(payload.get("category", "")),
                action=str(payload.get("action", "")),
                importance=payload.get("importance", 3),
                source=str(payload.get("source", "ai_inferred")),
                reason=str(payload.get("reason", "")),
                existing_memory_id=payload.get("existing_memory_id") or None,
                user=user,
            )
            return JSONResponse(result)
        except ForbiddenError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    base_routes = [
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
        Route("/health", health, methods=["GET"]),
        Route("/live", live, methods=["GET"]),
        Route("/ready", ready, methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
        Route("/login", login_get, methods=["GET"]),
        Route("/login", login_post, methods=["POST"]),
        Route("/logout", logout, methods=["POST", "GET"]),
        Route("/", root_redirect, methods=["GET"]),
        Route("/new", legacy_new, methods=["GET"]),
        Route("/memory/{memory_id:int}", legacy_memory, methods=["GET"]),
        Route("/admin", legacy_admin, methods=["GET"]),
        Route("/admin/search-stats", search_stats_get, methods=["GET"]),
        Route("/api/admin/search-stats", api_admin_search_stats, methods=["GET"]),
        Route("/api/admin/reprocess", api_admin_reprocess_list, methods=["GET"]),
        Route("/api/admin/reprocess", api_admin_reprocess_create, methods=["POST"]),
        Route("/api/admin/reprocess/{job_id:int}", api_admin_reprocess_get, methods=["GET"]),
        Route(
            "/api/admin/reprocess/{job_id:int}/cancel",
            api_admin_reprocess_cancel,
            methods=["POST"],
        ),
        Route(
            "/api/admin/reprocess/{job_id:int}/resume",
            api_admin_reprocess_resume,
            methods=["POST"],
        ),
        Route(
            "/api/admin/search-logs/datatable",
            api_admin_search_logs_datatable,
            methods=["GET"],
        ),
        Route(
            "/api/admin/top-queries/datatable",
            api_admin_top_queries_datatable,
            methods=["GET"],
        ),
        Route(
            "/api/admin/llm-usage/datatable",
            api_admin_llm_usage_datatable,
            methods=["GET"],
        ),
        Route("/memories", memories_index, methods=["GET"]),
        Route("/memories/new", memories_new_get, methods=["GET"]),
        Route("/memories/new", memories_new_post, methods=["POST"]),
        Route("/memories/analyze", memories_analyze_get, methods=["GET"]),
        Route("/memories/analyze", memories_analyze_post, methods=["POST"]),
        Route("/memories/drafts", memories_drafts_index, methods=["GET"]),
        Route("/memories/drafts/{draft_id:int}", memories_drafts_show, methods=["GET"]),
        Route("/memories/drafts/{draft_id:int}/confirm", memories_drafts_confirm, methods=["POST"]),
        Route("/memories/drafts/{draft_id:int}/reject", memories_drafts_reject, methods=["POST"]),
        Route("/memories/conversation", memories_conversation, methods=["GET"]),
        Route("/memories/conversation/extract", memories_conversation_extract, methods=["POST"]),
        Route("/memories/conversation/ingest", memories_conversation_ingest, methods=["POST"]),
        Route("/cognitive", cognitive_get, methods=["GET"]),
        Route("/cognitive/reason", cognitive_reason_post, methods=["POST"]),
        Route("/learning", learning_get, methods=["GET"]),
        Route("/learning/evaluate", learning_evaluate_post, methods=["POST"]),
        Route(
            "/learning/proposals/{proposal_id:int}/approve",
            learning_proposal_approve,
            methods=["POST"],
        ),
        Route("/learning/proposals/{proposal_id:int}/replay", learning_proposal_replay, methods=["POST"]),
        Route(
            "/learning/proposals/{proposal_id:int}/reject",
            learning_proposal_reject,
            methods=["POST"],
        ),
        Route("/memories/{memory_id:int}", memories_show, methods=["GET"]),
        Route(
            "/memories/{memory_id:int}/feedback",
            memories_feedback_post,
            methods=["POST"],
        ),
        Route("/memories/{memory_id:int}/edit", memories_edit_get, methods=["GET"]),
        Route("/memories/{memory_id:int}/update", memories_update, methods=["POST"]),
        Route("/memories/{memory_id:int}/supersede", memories_supersede, methods=["POST"]),
        Route("/memories/{memory_id:int}/delete", memories_delete, methods=["POST"]),
        Route("/search", search_page, methods=["GET"]),
        Route("/users", users_index, methods=["GET"]),
        Route("/users/new", users_new_get, methods=["GET"]),
        Route("/users/new", users_new_post, methods=["POST"]),
        Route("/users/{user_id:int}", users_show, methods=["GET"]),
        Route("/users/{user_id:int}/update", users_update, methods=["POST"]),
        Route("/users/{user_id:int}/assign", users_assign, methods=["POST"]),
        Route("/users/{user_id:int}/unassign", users_unassign, methods=["POST"]),
        Route("/users/{user_id:int}/regen", users_regen, methods=["POST"]),
        Route("/users/{user_id:int}/status", users_status, methods=["POST"]),
        Route("/users/{user_id:int}/role", users_role, methods=["POST"]),
        Route("/users/{user_id:int}/revoke", users_revoke, methods=["POST"]),
        Route("/projects", projects_index, methods=["GET"]),
        Route("/projects/new", projects_new_get, methods=["GET"]),
        Route("/projects/new", projects_new_post, methods=["POST"]),
        Route("/projects/{project_id:int}", projects_show, methods=["GET"]),
        Route("/projects/{project_id:int}/update", projects_update, methods=["POST"]),
        Route("/projects/{project_id:int}/delete", projects_delete, methods=["POST"]),
        Route("/projects/{project_id:int}/assign-user", projects_assign_user, methods=["POST"]),
        Route("/projects/{project_id:int}/members/remove", projects_member_remove, methods=["POST"]),
        Route("/api/projects/{project_id:int}/members", api_project_members, methods=["GET"]),
        Route("/audit", audit_get, methods=["GET"]),
        Route("/api/audit", api_audit, methods=["GET"]),
        Route("/api/context", api_context, methods=["GET"]),
        Route("/api/memories/datatable", api_memories_datatable, methods=["GET"]),
        Route("/api/cognitive/graph", api_cognitive_graph, methods=["GET"]),
        Route("/api/search", api_search, methods=["GET"]),
        Route("/api/save", api_save, methods=["POST"]),
        Route("/api/firewall/check", api_admission_check, methods=["POST"]),
        Route("/api/tasks", api_tasks, methods=["GET", "POST"]),
        Route("/api/tasks/{task_id:int}", api_task, methods=["GET"]),
        Route("/api/tasks/{task_id:int}/cancel", api_task, methods=["POST"]),
        Route("/api/memory/analyze", api_memory_analyze, methods=["POST"]),
        Route("/api/memory/extract", api_memory_extract, methods=["POST"]),
        Route("/api/memory/ingest", api_memory_ingest, methods=["POST"]),
        Route("/api/memory/reason", api_memory_reason, methods=["POST"]),
        Route("/api/memory/feedback", api_memory_feedback, methods=["POST"]),
        Route("/api/memory/{memory_id:int}/evaluate", api_memory_evaluate, methods=["GET"]),
        Route("/api/memory/commit", api_memory_commit, methods=["POST"]),
        Route("/api/memory/drafts", api_memory_drafts_list, methods=["GET"]),
        Route("/api/memory/drafts/{draft_id:int}", api_memory_draft_get, methods=["GET"]),
        Route("/api/memory/drafts/{draft_id:int}/confirm", api_memory_draft_confirm, methods=["POST"]),
        Route("/api/memory/drafts/{draft_id:int}/reject", api_memory_draft_reject, methods=["POST"]),
        Route("/api/memory/{memory_id:int}", api_update, methods=["PATCH"]),
        Route("/api/memory/{memory_id:int}/supersede", api_supersede, methods=["POST"]),
        Route("/api/memory/{memory_id:int}", api_delete, methods=["DELETE"]),
    ]
    from central_brain.search_engine.routes import create_search_engine_routes
    from central_brain.web.ui_admin import create_admin_routes
    from central_brain.web.ui_analytics import create_analytics_routes
    from central_brain.web.ui_bots import create_bot_routes
    from central_brain.web.ui_claims import create_claim_routes
    from central_brain.web.ui_clients import create_client_routes
    from central_brain.web.ui_code import create_code_routes
    from central_brain.web.ui_connectors import create_connector_routes
    from central_brain.web.ui_decisions import create_decision_routes
    from central_brain.web.ui_governance import create_governance_routes
    from central_brain.web.ui_meetings import create_meeting_routes
    from central_brain.web.ui_modules import create_module_routes
    from central_brain.web.ui_notifications import create_notification_routes
    from central_brain.web.ui_people import create_people_routes
    from central_brain.web.ui_playbooks import create_playbook_routes
    from central_brain.web.ui_sso import create_sso_routes
    from central_brain.web.ui_teams import create_team_routes

    return (
        base_routes
        + create_admin_routes(db)
        + create_team_routes(db)
        + create_bot_routes(db)
        + create_connector_routes(db)
        + create_governance_routes(db)
        + create_client_routes(db)
        + create_people_routes(db)
        + create_decision_routes(db)
        + create_meeting_routes(db)
        + create_playbook_routes(db)
        + create_notification_routes(db)
        + create_analytics_routes(db)
        + create_sso_routes(db)
        + create_code_routes(db)
        + create_claim_routes(db)
        + create_module_routes(db)
        + create_search_engine_routes(db)
    )
