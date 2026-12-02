"""2.0 claim UI: claim/evidence/verify, conflicts, history panels, "why" payloads, eval lab page."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from central_brain.db.database import Database
from central_brain.models import (
    EVIDENCE_KINDS,
    STABILITIES,
    VERIFICATION_STATUSES,
    ForbiddenError,
    Memory,
    User,
    ValidationError,
)
from central_brain.web.caps import caps_for
from central_brain.web.ui import (
    _base,
    _esc,
    _options,
    _project_field,
    _project_names,
    _render,
    _require_user,
)

_VERIFY_PILL = {"verified": "mem-pill-ok", "disputed": "mem-pill-danger"}
_STABILITY_PILL = {"stable": "mem-pill-ok", "volatile": "mem-pill-warn"}


# --- Form fields (new / edit memory) ---


def claim_form_fields(mem: Memory | None = None, *, edit: bool = False) -> str:
    scope = mem.scope if mem else ""
    stability = mem.stability if mem else "moderate"
    valid_until = (mem.valid_until or "") if mem else ""
    reason = (
        '<div class="col-md-12"><label class="form-label" for="reason">Change reason</label>'
        '<input class="form-control" id="reason" name="reason" maxlength="1000" '
        'placeholder="Why this change? (stored in version history)"></div>'
        if edit
        else ""
    )
    return f"""
<fieldset class="border rounded p-3 mb-3">
  <legend class="float-none w-auto px-2 small fw-bold text-muted mb-0">Claim (2.0)</legend>
  <div class="row g-3">
    <div class="col-md-6">
      <label class="form-label" for="scope">Scope</label>
      <input class="form-control" id="scope" name="scope" maxlength="200" value="{_esc(scope)}"
        placeholder="e.g. legacy MVC app (empty = project-wide)">
    </div>
    <div class="col-md-3">
      <label class="form-label" for="stability">Stability</label>
      <select class="form-select" id="stability" name="stability">{_options(STABILITIES, stability)}</select>
    </div>
    <div class="col-md-3">
      <label class="form-label" for="valid_until">Valid until</label>
      <input class="form-control" id="valid_until" name="valid_until" value="{_esc(valid_until)}"
        placeholder="YYYY-MM-DDTHH:MM:SSZ">
    </div>
    <div class="col-md-3">
      <label class="form-label" for="evidence_kind">Add evidence</label>
      <select class="form-select" id="evidence_kind" name="evidence_kind">
        <option value="">(none)</option>{_options(EVIDENCE_KINDS)}
      </select>
    </div>
    <div class="col-md-4">
      <label class="form-label" for="evidence_ref">Evidence ref</label>
      <input class="form-control" id="evidence_ref" name="evidence_ref" maxlength="500"
        placeholder="file path, ticket, doc URL">
    </div>
    <div class="col-md-5">
      <label class="form-label" for="evidence_excerpt">Evidence excerpt</label>
      <input class="form-control" id="evidence_excerpt" name="evidence_excerpt" maxlength="1000">
    </div>
    {reason}
  </div>
</fieldset>"""


def _form_evidence(form: Any) -> list[dict[str, str]] | None:
    kind = str(form.get("evidence_kind", "") or "").strip()
    ref = str(form.get("evidence_ref", "") or "").strip()
    excerpt = str(form.get("evidence_excerpt", "") or "").strip()
    if not kind and not ref and not excerpt:
        return None
    if not kind:
        raise ValidationError("Choose an evidence kind")
    return [{"kind": kind, "ref": ref, "excerpt": excerpt}]


def claim_kwargs_from_form(form: Any, existing: Memory | None = None) -> dict[str, Any]:
    """Claim kwargs for db.save / db.update. On update, evidence is appended."""
    out: dict[str, Any] = {}
    scope = str(form.get("scope", "") or "").strip()
    if existing is None:
        if scope:
            out["scope"] = scope
    elif scope != existing.scope:
        out["scope"] = scope
    stability = str(form.get("stability", "") or "").strip()
    if stability and (existing is None or stability != existing.stability):
        out["stability"] = stability
    valid_until = str(form.get("valid_until", "") or "").strip()
    if valid_until and (existing is None or valid_until != (existing.valid_until or "")):
        out["valid_until"] = valid_until
    added = _form_evidence(form)
    if added:
        out["evidence"] = (list(existing.evidence) if existing else []) + added
    reason = str(form.get("reason", "") or "").strip()
    if reason and existing is not None:
        out["reason"] = reason
    return out


# --- Memory detail panels ---


def _card(title: str, icon: str, body: str, badge: str = "") -> str:
    return f"""
<div class="card mem-card mb-4">
  <div class="card-header py-3 d-flex justify-content-between align-items-center flex-wrap gap-2">
    <h2 class="h6 m-0 font-weight-bold text-primary">
      <i class="fas {icon} me-1" aria-hidden="true"></i> {title}
    </h2>
    {badge}
  </div>
  <div class="card-body">{body}</div>
</div>"""


_AUTO_POLL_JS = """
<script>
(function () {
  var box = document.getElementById('auto-claims-status');
  if (!box) return;
  var url = box.getAttribute('data-status-url');
  var tries = 0;
  var timer = setInterval(function () {
    tries += 1;
    fetch(url, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.pending) { clearInterval(timer); window.location.reload(); }
        else if (tries >= 30) { clearInterval(timer); box.textContent = 'Still analysing — refresh later to see the result.'; }
      })
      .catch(function () { if (tries >= 30) clearInterval(timer); });
  }, 2000);
})();
</script>"""


def claim_block(mem: Memory, *, auto_queued: bool = False) -> str:
    verif = mem.verification_status or "unverified"
    pills = (
        f'<span class="mem-pill {_VERIFY_PILL.get(verif, "mem-pill-muted")}">{_esc(verif)}</span> '
        f'<span class="mem-pill {_STABILITY_PILL.get(mem.stability, "mem-pill-muted")}">'
        f"{_esc(mem.stability)}</span> "
        + (
            f'<span class="mem-pill mem-pill-info">scope: {_esc(mem.scope)}</span>'
            if mem.scope
            else '<span class="mem-pill mem-pill-muted">project-wide</span>'
        )
    )
    if mem.evidence:
        items = "".join(
            "<li class=\"mb-1\">"
            f'<span class="mem-pill mem-pill-primary">{_esc(e.get("kind"))}</span> '
            f"<code>{_esc(e.get('ref') or '—')}</code>"
            + (f' <span class="text-muted">— {_esc(e.get("excerpt"))}</span>' if e.get("excerpt") else "")
            + (f' <small class="text-muted">({_esc(e.get("added_at"))})</small>' if e.get("added_at") else "")
            + "</li>"
            for e in mem.evidence
        )
        evidence_html = f'<ul class="list-unstyled small mb-0">{items}</ul>'
    else:
        evidence_html = '<p class="small text-muted mb-0">No evidence recorded.</p>'
    auto_notice = (
        f'<div class="alert alert-info py-2 small" id="auto-claims-status" '
        f'data-status-url="/memories/{_esc(mem.id)}/auto-claims/status">'
        '<i class="fas fa-spinner fa-spin me-1" aria-hidden="true"></i>'
        "Auto-analysing claim (scope, stability, evidence)…</div>" + _AUTO_POLL_JS
        if auto_queued
        else ""
    )
    auto_button = (
        "<!--cb:if memory.write-->"
        f'<form method="post" action="/memories/{_esc(mem.id)}/auto-claims" class="m-0">'
        '<button class="btn btn-sm btn-outline-primary" type="submit" '
        'title="Run llm_enrich, embeddings, conflicts and quality for this memory now">'
        '<i class="fas fa-magic me-1" aria-hidden="true"></i>Auto-fill</button></form>'
        "<!--cb:endif-->"
    )
    body = f"""
{auto_notice}
<div class="mem-show-meta">{pills}</div>
<div class="mem-eval-grid">
  <div>
    <div class="mem-section-label">Validity</div>
    <dl class="mem-dl" style="margin-top:0">
      <dt>Valid from</dt><dd>{_esc(mem.valid_from or "—")}</dd>
      <dt>Valid until</dt><dd>{_esc(mem.valid_until or "open")}</dd>
      <dt>Last verified</dt><dd>{_esc(mem.last_verified_at or "never")}</dd>
      <dt>Author</dt><dd>{_esc(mem.author_user_id or "—")}</dd>
    </dl>
  </div>
  <div>
    <div class="mem-section-label">Evidence</div>
    {evidence_html}
  </div>
</div>
<!--cb:if memory.write--><hr>
<form method="post" action="/memories/{_esc(mem.id)}/verify" class="row g-2 align-items-end">
  <div class="col-md-2">
    <label class="form-label small" for="v_status">Verification</label>
    <select class="form-select form-select-sm" id="v_status" name="status">{_options(VERIFICATION_STATUSES, "verified")}</select>
  </div>
  <div class="col-md-2">
    <label class="form-label small" for="v_kind">Evidence kind</label>
    <select class="form-select form-select-sm" id="v_kind" name="evidence_kind">
      <option value="">(none)</option>{_options(EVIDENCE_KINDS)}
    </select>
  </div>
  <div class="col-md-3">
    <label class="form-label small" for="v_ref">Ref</label>
    <input class="form-control form-control-sm" id="v_ref" name="evidence_ref" maxlength="500">
  </div>
  <div class="col-md-3">
    <label class="form-label small" for="v_reason">Reason</label>
    <input class="form-control form-control-sm" id="v_reason" name="reason" maxlength="1000">
  </div>
  <div class="col-md-2">
    <button class="btn btn-sm btn-success w-100" type="submit"><i class="fas fa-check me-1"></i>Record</button>
  </div>
</form><!--cb:endif-->"""
    return _card("Claim &amp; evidence", "fa-balance-scale", body, badge=auto_button)


def conflicts_block(db: Database, mem: Memory, user: User) -> str:
    links = list(
        db.list_memory_links(
            memory_id=mem.id, relationship="contradicts", status="active", user=user, limit=20
        )
    )
    if not links:
        return ""
    rows: list[str] = []
    for link in links:
        note = link.note_data()
        kind = note.get("kind") or "contradicts"
        newer_id = int(note.get("newer_id") or link.from_memory_id)
        older_id = int(note.get("older_id") or link.to_memory_id)
        other_id = link.to_memory_id if link.from_memory_id == mem.id else link.from_memory_id
        other = db.get(int(other_id))
        snippet = (other.content if other else "")[:220]
        action = f"/memories/{_esc(mem.id)}/conflicts/{_esc(link.id)}/resolve"
        rows.append(
            f"""
<div class="mem-rel-item" style="cursor:default">
  <div class="mem-rel-body">
    <div class="mem-rel-top">
      <a class="mem-rel-id" href="/memories/{_esc(other_id)}">#{_esc(other_id)}</a>
      <span class="mem-pill mem-rel-type-contradicts">{_esc(kind)}</span>
      <span class="mem-pill mem-pill-muted">newer #{_esc(newer_id)} · older #{_esc(older_id)}</span>
      <span class="mem-pill mem-pill-muted">link #{_esc(link.id)}</span>
    </div>
    <p class="mem-rel-snippet">{_esc(snippet)}</p>
    <p class="small text-muted mb-2">{_esc(note.get("reason") or "")}</p>
    <!--cb:if conflict.resolve--><div class="d-flex flex-wrap gap-2 align-items-end">
      <form method="post" action="{action}" class="d-inline">
        <input type="hidden" name="resolution" value="supersede">
        <input type="hidden" name="keep_id" value="{_esc(newer_id)}">
        <button class="btn btn-sm btn-warning" type="submit">Keep newer #{_esc(newer_id)}</button>
      </form>
      <form method="post" action="{action}" class="d-inline">
        <input type="hidden" name="resolution" value="supersede">
        <input type="hidden" name="keep_id" value="{_esc(older_id)}">
        <button class="btn btn-sm btn-outline-warning" type="submit">Keep older #{_esc(older_id)}</button>
      </form>
      <form method="post" action="{action}" class="d-flex gap-1 align-items-end">
        <input type="hidden" name="resolution" value="scope_split">
        <input class="form-control form-control-sm" name="scope_newer" placeholder="scope for #{_esc(newer_id)}" maxlength="200" required>
        <input class="form-control form-control-sm" name="scope_older" placeholder="scope for #{_esc(older_id)}" maxlength="200" required>
        <button class="btn btn-sm btn-outline-info text-nowrap" type="submit">Scope split</button>
      </form>
      <form method="post" action="{action}" class="d-inline">
        <input type="hidden" name="resolution" value="dismiss">
        <button class="btn btn-sm btn-outline-secondary" type="submit">Dismiss</button>
      </form>
    </div><!--cb:else--><p class="small text-muted mb-0 cb-resolve-locked"><i class="fas fa-lock me-1" aria-hidden="true"></i>Resolving needs Project admin.</p><!--cb:endif-->
  </div>
</div>"""
        )
    badge = f'<span class="mem-pill mem-pill-danger">{len(links)} open</span>'
    intro = (
        '<p class="small text-muted mb-3">Detected by the conflict engine. Nothing is superseded '
        "until you choose a resolution.</p>"
    )
    return _card("Open conflicts", "fa-exclamation-triangle", intro + "".join(rows), badge)


def history_block(db: Database, mem: Memory, user: User) -> str:
    try:
        hist = db.history(mem.id, user=user)
    except (KeyError, ForbiddenError):
        return ""
    chain = hist.get("chain") or []
    chain_html = ""
    if len(chain) > 1:
        steps = []
        for c in chain:
            cls = "mem-pill-ok" if c["status"] == "active" else "mem-pill-muted"
            label = f"#{c['id']} {c['status']}"
            if c["id"] == mem.id:
                steps.append(f'<span class="mem-pill {cls}"><strong>{_esc(label)}</strong></span>')
            else:
                steps.append(
                    f'<a class="mem-pill {cls}" href="/memories/{_esc(c["id"])}">{_esc(label)}</a>'
                )
        chain_html = (
            '<div class="mem-section-label">Supersession chain (oldest → newest)</div>'
            f'<div class="mem-show-meta">{" → ".join(steps)}</div>'
        )
    versions = hist.get("versions") or []
    if versions:
        rows = "".join(
            "<tr>"
            f"<td>v{_esc(v['version'])}</td>"
            f"<td><span class=\"mem-pill mem-pill-muted\">{_esc(v['change_kind'])}</span></td>"
            f"<td class=\"small\">{_esc(v['reason'] or '—')}</td>"
            f"<td class=\"small\">{_esc(v['actor_user_id'] or 'system')}</td>"
            f"<td class=\"small text-muted\">{_esc(v['created_at'])}</td>"
            "</tr>"
            for v in versions[:30]
        )
        versions_html = (
            '<div class="mem-section-label">Versions</div>'
            '<div class="table-responsive"><table class="table table-sm mb-0">'
            "<thead><tr><th>Ver</th><th>Change</th><th>Reason</th><th>Actor</th><th>At</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div>"
        )
    else:
        versions_html = '<p class="small text-muted mb-0">No version rows yet (pre-2.0 memory; run Reprocess → backfill).</p>'
    badge = f'<span class="mem-pill mem-pill-muted">{len(versions)} version{"s" if len(versions) != 1 else ""}</span>'
    return _card("History", "fa-history", chain_html + versions_html, badge)


# --- Search "why" ---


def why_html(mem: Any) -> str:
    why = getattr(mem, "why", None)
    note = getattr(mem, "conflict_note", None)
    if not why and not note:
        return ""
    parts: list[str] = []
    if why:
        ranks = []
        if why.get("keyword_rank"):
            ranks.append(f"keyword #{why['keyword_rank']}")
        if why.get("semantic_rank"):
            sim = why.get("semantic_similarity")
            ranks.append(
                f"semantic #{why['semantic_rank']}" + (f" (sim {sim})" if sim is not None else "")
            )
        parts.append(
            f"<div><strong>{_esc(why.get('ranker', ''))}</strong> score {_esc(why.get('score'))}"
            + (f" · {_esc(', '.join(ranks))}" if ranks else "")
            + "</div>"
        )
        mult = why.get("multipliers") or {}
        if mult:
            parts.append(
                "<div>"
                + " ".join(
                    f'<span class="badge text-bg-light border">{_esc(k)} ×{_esc(v)}</span>'
                    for k, v in mult.items()
                )
                + "</div>"
            )
        reasons = why.get("reasons") or []
        if reasons:
            parts.append(
                '<ul class="mb-0 ps-3">' + "".join(f"<li>{_esc(r)}</li>" for r in reasons) + "</ul>"
            )
    if note:
        parts.append(f'<div class="text-danger">{_esc(note)}</div>')
    return (
        '<details class="small mt-1" style="max-width:28rem;white-space:normal">'
        '<summary class="text-primary">Why this memory?</summary>'
        f'<div class="border rounded p-2 mt-1 bg-light">{"".join(parts)}</div></details>'
    )


# --- Routes ---


def _metric(metrics: dict[str, Any], key: str) -> str:
    val = metrics.get(key)
    return "—" if val is None else _esc(val)


_RUN_COLS = (
    "recall@5",
    "recall@10",
    "precision@5",
    "mrr",
    "citation_coverage",
    "idk_accuracy",
    "false_abstain_rate",
    "latency_ms_p95",
    "duplicate_rate",
    "contradiction_rate",
    "stale_rate",
)


def create_claim_routes(db: Database) -> list[Route]:
    def _back(mid: int, *, message: str = "", error: str = "") -> Response:
        qs = ("message=" + quote(message)) if message else ("error=" + quote(error))
        return RedirectResponse(f"/memories/{mid}?{qs}", status_code=303)

    async def memory_verify_post(request: Request) -> Response:
        user = _require_user(request)
        mid = int(request.path_params["memory_id"])
        form = await request.form()
        try:
            db.verify(
                mid,
                status=str(form.get("status", "verified")),
                evidence=_form_evidence(form),
                reason=str(form.get("reason", "") or ""),
                user=user,
            )
            return _back(mid, message="Verification recorded")
        except (ValidationError, ForbiddenError, KeyError, ValueError) as exc:
            return _back(mid, error=str(exc))

    async def memory_auto_claims_post(request: Request) -> Response:
        from central_brain.intelligence import auto_claims

        user = _require_user(request)
        mid = int(request.path_params["memory_id"])
        try:
            db.require_memory_access(user, mid)
        except (ForbiddenError, KeyError) as exc:
            return _back(mid, error=str(exc))
        try:
            results = await run_in_threadpool(
                auto_claims.run_for_memory, db, mid, force=True, actor_id=user.id
            )
        except Exception as exc:
            return _back(mid, error=f"Auto-fill failed: {type(exc).__name__}")
        return _back(mid, message="Auto-fill — " + auto_claims.summarize(results))

    async def memory_auto_claims_status(request: Request) -> Response:
        from central_brain.intelligence import auto_claims

        user = _require_user(request)
        mid = int(request.path_params["memory_id"])
        try:
            db.require_memory_access(user, mid)
        except (ForbiddenError, KeyError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse({"pending": auto_claims.pending(mid)})

    async def memory_conflict_resolve_post(request: Request) -> Response:
        from central_brain.intelligence.conflicts import resolve_conflict

        user = _require_user(request)
        mid = int(request.path_params["memory_id"])
        link_id = int(request.path_params["link_id"])
        form = await request.form()
        try:
            keep_raw = str(form.get("keep_id", "") or "0")
            keep_id = int(keep_raw) if keep_raw.isdigit() else 0
            resolution = str(form.get("resolution", ""))
            resolve_conflict(
                db,
                link_id,
                resolution=resolution,
                keep_id=keep_id,
                scope_newer=str(form.get("scope_newer", "") or ""),
                scope_older=str(form.get("scope_older", "") or ""),
                reason=str(form.get("reason", "") or "resolved in UI"),
                user=user,
            )
            target = keep_id if resolution == "supersede" and keep_id else mid
            return _back(target, message=f"Conflict #{link_id} resolved ({resolution})")
        except (ValidationError, ForbiddenError, KeyError, ValueError) as exc:
            return _back(mid, error=str(exc))

    def _weekly_card(db_: Any, project: str) -> str:
        from central_brain.runtime.eval_schedule import status

        try:
            st = status(db_)
        except Exception:  # noqa: BLE001 - informational card
            return ""
        sched = st.get("schedule")
        if not sched:
            head = '<p class="small mb-1">Weekly eval: <strong>off</strong>.</p>'
        else:
            head = (
                f'<p class="small mb-1">Weekly eval: <strong>{_esc(sched)}</strong> '
                f"({_esc(st.get('timezone') or '')}); next run {_esc(st.get('next_run') or '-')}.</p>"
            )
        base = ", ".join(f"{_esc(k)} &ge; {_esc(v)}" for k, v in (st.get("baseline") or {}).items())
        res = ((st.get("state") or {}).get("results") or {}).get(project)
        if not res:
            last = '<p class="small text-muted mb-0">No weekly run for this project yet.</p>'
        elif res.get("error"):
            last = f'<div class="alert alert-danger small mb-0">Last weekly run failed: {_esc(res["error"])}</div>'
        elif res.get("regression"):
            last = (
                '<div class="alert alert-danger small mb-0"><strong>Regression</strong> in run '
                f"#{_esc(res.get('run_id'))}: {_esc('; '.join(res.get('failures') or []))}</div>"
            )
        else:
            last = (
                f'<div class="alert alert-success small mb-0">Last weekly run #{_esc(res.get("run_id"))} '
                "is at or above baseline.</div>"
            )
        return head + f'<p class="small text-muted mb-1">Baseline: {base}</p>' + last

    async def eval_get(request: Request) -> Response:
        from central_brain.intelligence.eval_lab import list_questions, list_runs

        user = _require_user(request)
        names = _project_names(user, db)
        project = request.query_params.get("project", "").strip() or (names[0] if names else "")
        questions_html = runs_html = ""
        error = request.query_params.get("error", "")
        gates = caps_for(user).gates(project or None)
        can_run = bool(project) and gates["eval.run"]
        if project:
            try:
                questions = list_questions(db, project, user=user)
                runs = list_runs(db, project, user=user, limit=20)
            except (ForbiddenError, ValidationError) as exc:
                questions, runs, error = [], [], str(exc)
            if questions:
                qrows = "".join(
                    "<tr>"
                    f"<td>{_esc(q['id'])}</td>"
                    f"<td>{_esc(q['question'])}</td>"
                    "<td>"
                    + (
                        '<span class="badge text-bg-secondary">expect unknown</span>'
                        if q["expect_unknown"]
                        else " ".join(
                            f'<a href="/memories/{_esc(i)}">#{_esc(i)}</a>' for i in q["expected_memory_ids"]
                        )
                    )
                    + "</td>"
                    f"<td class=\"small\">{_esc(', '.join(q['tags']))}</td>"
                    + (
                        f'<td><form method="post" action="/eval/questions/{_esc(q["id"])}/delete" '
                        "onsubmit=\"return confirm('Delete question?');\">"
                        f'<input type="hidden" name="project" value="{_esc(project)}">'
                        '<button class="btn btn-sm btn-outline-danger">Delete</button></form></td>'
                        if can_run
                        else "<td></td>"
                    )
                    + "</tr>"
                    for q in questions
                )
                questions_html = (
                    '<div class="table-responsive"><table class="table table-sm table-striped align-middle">'
                    "<thead><tr><th>ID</th><th>Question</th><th>Expected</th><th>Tags</th><th></th></tr></thead>"
                    f"<tbody>{qrows}</tbody></table></div>"
                )
            else:
                questions_html = '<div class="alert alert-secondary">No golden questions yet.</div>'
            if runs:
                head = "".join(f"<th>{_esc(c)}</th>" for c in _RUN_COLS)
                rrows = "".join(
                    "<tr>"
                    f"<td>{_esc(r['id'])}</td>"
                    f"<td>{_esc((r.get('config') or {}).get('ranker', ''))}"
                    + (
                        ' <span class="badge text-bg-info">weekly</span>'
                        if (r.get("config") or {}).get("trigger") == "weekly"
                        else ""
                    )
                    + "</td>"
                    f"<td>{_esc((r.get('config') or {}).get('mode', ''))}</td>"
                    + "".join(f"<td>{_metric(r.get('metrics') or {}, c)}</td>" for c in _RUN_COLS)
                    + f"<td class=\"small text-muted\">{_esc(r['created_at'])}</td></tr>"
                    for r in runs
                )
                runs_html = (
                    '<div class="table-responsive"><table class="table table-sm table-striped align-middle">'
                    f"<thead><tr><th>Run</th><th>Ranker</th><th>Mode</th>{head}<th>At</th></tr></thead>"
                    f"<tbody>{rrows}</tbody></table></div>"
                )
            else:
                runs_html = '<div class="alert alert-secondary">No runs yet.</div>'
        body = _render(
            "eval.html",
            gates=gates if project else None,
            project=_esc(project),
            project_field=_project_field(user, db, project, html_id="eval_project"),
            questions=questions_html,
            runs=runs_html,
            weekly=_weekly_card(db, project),
        )
        return HTMLResponse(
            _base(
                "Eval lab",
                body,
                message=request.query_params.get("message", ""),
                error=error,
                user=user,
            )
        )

    def _eval_back(project: str, *, message: str = "", error: str = "") -> Response:
        qs = "project=" + quote(project)
        qs += ("&message=" + quote(message)) if message else ("&error=" + quote(error))
        return RedirectResponse(f"/eval?{qs}", status_code=303)

    async def eval_question_post(request: Request) -> Response:
        from central_brain.intelligence.eval_lab import save_question

        user = _require_user(request)
        form = await request.form()
        project = str(form.get("project", "")).strip()
        try:
            raw_ids = str(form.get("expected_memory_ids", "") or "")
            tokens = [x.strip().lstrip("#") for x in raw_ids.replace(",", " ").split()]
            ids = [int(x) for x in tokens if x.isdigit()]
            tags = [t.strip() for t in str(form.get("tags", "") or "").split(",") if t.strip()]
            q = save_question(
                db,
                project,
                str(form.get("question", "")),
                expected_memory_ids=ids,
                expect_unknown=bool(form.get("expect_unknown")),
                tags=tags,
                user=user,
            )
            return _eval_back(project, message=f"Saved question #{q['id']}")
        except (ValidationError, ForbiddenError, ValueError) as exc:
            return _eval_back(project, error=str(exc))

    async def eval_question_delete_post(request: Request) -> Response:
        from central_brain.intelligence.eval_lab import delete_question

        user = _require_user(request)
        form = await request.form()
        project = str(form.get("project", "")).strip()
        qid = int(request.path_params["question_id"])
        try:
            delete_question(db, qid, user=user)
            return _eval_back(project, message=f"Deleted question #{qid}")
        except (ForbiddenError, KeyError) as exc:
            return _eval_back(project, error=str(exc))

    async def eval_run_post(request: Request) -> Response:
        from central_brain.intelligence.eval_lab import run_eval

        user = _require_user(request)
        form = await request.form()
        project = str(form.get("project", "")).strip()
        ranker = str(form.get("ranker", "rrf") or "rrf")
        try:
            rankers = ["rrf", "legacy", "r2"] if ranker == "both" else [ranker]
            ids = [run_eval(db, project, ranker=r, user=user)["run_id"] for r in rankers]
            return _eval_back(project, message="Eval run " + ", ".join(f"#{i}" for i in ids) + " complete")
        except (ValidationError, ForbiddenError, ValueError) as exc:
            return _eval_back(project, error=str(exc))

    return [
        Route("/memories/{memory_id:int}/verify", memory_verify_post, methods=["POST"]),
        Route("/memories/{memory_id:int}/auto-claims", memory_auto_claims_post, methods=["POST"]),
        Route(
            "/memories/{memory_id:int}/auto-claims/status",
            memory_auto_claims_status,
            methods=["GET"],
        ),
        Route(
            "/memories/{memory_id:int}/conflicts/{link_id:int}/resolve",
            memory_conflict_resolve_post,
            methods=["POST"],
        ),
        Route("/eval", eval_get, methods=["GET"]),
        Route("/eval/questions", eval_question_post, methods=["POST"]),
        Route("/eval/questions/{question_id:int}/delete", eval_question_delete_post, methods=["POST"]),
        Route("/eval/run", eval_run_post, methods=["POST"]),
    ]
