"""Core memory, eval, reprocess, and draft MCP tools."""

from __future__ import annotations

from typing import Any

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_context(project: str, focus_query: str = "", detail: str = "compact") -> str:
    """Return compact active-project context for Cursor (architecture, decisions, rules).

    focus_query ranks matching memories first. detail="compact" (default) prunes to
    the token budget and returns slim memory rows; detail="full" returns untrimmed rows.
    Read-only: never modifies stored memories.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.context_pack import build_context_base
        from central_brain.intelligence.enrich import enrich_context_payload
        from central_brain.intelligence.fast_path import use_fast_path

        db = get_db()
        memories = db.context(project, user=user, focus_query=focus_query)
        payload, packed_memories = build_context_base(project, memories, detail=detail)
        payload = enrich_context_payload(
            db,
            packed_memories,
            user,
            base=payload,
            focus_query=focus_query,
            fast=use_fast_path(user),
        )
        return _ok(payload)
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_search(
    query: str,
    project: str = "",
    category: str = "",
    limit: int = 10,
    mode: str = "hybrid",
    as_of: str = "",
    ranker: str = "",
) -> str:
    """Search memories valid now (keyword / semantic / hybrid). Default mode is hybrid.

    answer_status is "answered" or "no_confident_match". On no_confident_match,
    memories is empty (I don't know); weak hits, if any, are in low_confidence_hits
    and must not be used as answers. `confidence` explains the decision.
    Each result carries `why` (ranker, ranks, multipliers, reasons). Open conflicts in
    the result set are resolved: the losing claim gets `conflict_note` and is demoted.
    as_of="2026-01-31" returns claims that were valid at that time (includes superseded).
    ranker="rrf" (default) or "legacy" pins the hybrid ranker for comparison.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.abstention import apply_to_payload
        from central_brain.intelligence.context_pack import (
            query_rewrite_enabled,
            rewrite_query,
        )
        from central_brain.intelligence.enrich import enrich_search_payload
        from central_brain.intelligence.fast_path import use_fast_path
        from central_brain.search_log import search_with_confidence

        db = get_db()
        fast = use_fast_path(user)
        search_q = query
        rewrite_meta = None
        if not fast and query_rewrite_enabled() and (query or "").strip():
            rewrite_meta = rewrite_query(query)
            if rewrite_meta.get("query"):
                search_q = str(rewrite_meta["query"])
            if not category and rewrite_meta.get("categories"):
                cats = rewrite_meta["categories"]
                if len(cats) == 1:
                    category = str(cats[0])
        memories, low_hits, confidence = search_with_confidence(
            db,
            query=search_q,
            project=project,
            category=category,
            limit=limit,
            user=user,
            mode=mode,
            source="mcp",
            as_of=as_of,
            ranker=ranker,
        )
        payload = {
            "query": query,
            "search_query": search_q,
            "mode": mode or "hybrid",
            "memories": [m.to_dict() for m in memories],
        }
        if as_of:
            payload["as_of"] = as_of
        apply_to_payload(payload, low_hits, confidence)
        payload = enrich_search_payload(
            db,
            memories,
            user,
            project=project,
            query=search_q,
            base=payload,
            rewrite_meta=rewrite_meta,
            fast=fast,
        )
        return _ok(payload)
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_admission_check(
    project: str,
    category: str,
    content: str,
    source: str = "ai_inferred",
    scope: str = "",
    evidence: list[dict[str, Any]] | None = None,
) -> str:
    """Dry-run the Memory Firewall on a candidate memory without saving anything.

    Returns outcome admit | draft | reject, the quality score, duplicate / related memory ids and each stage
    (secret, sensitive, normalize, duplicate, contradiction, scope, evidence, quality, approval) with its verdict.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence import firewall

        adm = firewall.admit(get_db(), project=project, category=category, content=content, source=source,
                             user=user, scope=scope, evidence=evidence)
        return _ok(adm.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_save(
    project: str,
    category: str,
    content: str,
    importance: int = 3,
    source: str = "ai_inferred",
    scope: str = "",
    evidence: list[dict[str, Any]] | None = None,
    stability: str = "",
    valid_from: str = "",
    valid_until: str = "",
) -> str:
    """Save a durable coding memory (a versioned claim).

    Optional claim fields: scope (e.g. "legacy MVC services"), evidence
    [{kind, ref, excerpt}] where kind is repo_config|approved_doc|human_decision|
    code_change|conversation|generated_analysis|llm_inference, stability
    stable|moderate|volatile, valid_from / valid_until (ISO dates).
    If MEMORY_PROPOSE_ON_SAVE=true and no claim fields are given, analyzes then
    auto_safe (SAVE live or draft). Response may include `conflicts` detected.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence import firewall
        from central_brain.intelligence.conflicts import after_write
        from central_brain.intelligence.memory import MemoryIntelligence

        db = get_db()
        intel = MemoryIntelligence(db)
        has_claim = bool(scope or evidence or stability or valid_from or valid_until)
        # Phase 13.3: Memory Firewall admission pipeline (reject / draft / proceed).
        fw = firewall.gate(db, project=project, category=category, content=content, importance=importance,
                           source=source, user=user, scope=scope, evidence=evidence, surface="mcp")
        if fw["action"] == "reject":
            return _err(fw["message"])
        if fw["action"] == "draft":
            return _ok(fw["result"])
        if db.bot_must_draft(user, project):
            # Phase 11.2: bot writes to client/shared spaces wait for a human.
            decision = intel.propose(
                project=project,
                category=category,
                content=content,
                importance=importance,
                source=source,
                user=user,
            )
            out = decision.to_dict()
            out["review_required"] = True
            out["note"] = "Saved as a draft for a person to confirm (bot policy for this space)."
            return _ok(out)
        if intel.propose_on_save and not has_claim:
            outcome = intel.propose_with_auto_safe(
                project=project,
                category=category,
                content=content,
                importance=importance,
                source=source,
                user=user,
            )
            return _ok(outcome)
        mem = db.save(
            project=project,
            category=category,
            content=content,
            importance=importance,
            source=source,
            user=user,
            scope=scope or None,
            evidence=evidence,
            stability=stability or None,
            valid_from=valid_from or None,
            valid_until=valid_until or None,
        )
        payload = mem.to_dict()
        conflicts = after_write(db, mem)
        if conflicts:
            payload["conflicts"] = conflicts
        if fw["firewall"]["reasons"] or fw["firewall"]["mode"] != "enforce":
            payload["firewall"] = fw["firewall"]
        return _ok(payload)
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_update(
    memory_id: int,
    content: str = "",
    importance: str = "",
    status: str = "",
    scope: str = "",
    evidence: list[dict[str, Any]] | None = None,
    stability: str = "",
    valid_until: str = "",
    reason: str = "",
) -> str:
    """Update an existing memory (typo / importance / scope / evidence). Empty strings leave
    fields unchanged; evidence (when given) replaces the list. Every update writes a
    version row (see memory_history). Prefer memory_supersede when the fact changed."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        mem = get_db().update(
            memory_id,
            content=content,
            importance=importance,
            status=status,
            user=user,
            scope=scope or None,
            evidence=evidence,
            stability=stability or None,
            valid_until=valid_until or None,
            reason=reason,
        )
        return _ok(mem.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_supersede(
    memory_id: int,
    replacement_content: str,
    reason: str = "",
    evidence: list[dict[str, Any]] | None = None,
    scope: str = "",
    effective_at: str = "",
) -> str:
    """Close a claim and create its replacement: old.valid_until = new.valid_from.

    reason / evidence explain why the fact changed; scope defaults to the old scope.
    The old claim stays queryable with memory_search(as_of=...) and memory_history.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        result = get_db().supersede(
            memory_id,
            replacement_content,
            user=user,
            reason=reason,
            evidence=evidence,
            scope=scope or None,
            effective_at=effective_at or None,
        )
        return _ok(result)
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_history(memory_id: int) -> str:
    """Supersede chain (oldest → newest, with validity windows) and version rows for a memory."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        return _ok(get_db().history(memory_id, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_verify(
    memory_id: int,
    status: str = "verified",
    evidence: list[dict[str, Any]] | None = None,
    reason: str = "",
) -> str:
    """Mark a memory verified / unverified / disputed and optionally append evidence.

    Verified claims rank higher and win open conflicts; disputed claims are demoted.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        mem = get_db().verify(
            memory_id, status=status, evidence=evidence, reason=reason, user=user
        )
        return _ok(mem.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_conflicts(project: str, status: str = "open", limit: int = 50) -> str:
    """List conflict links (status open|resolved|dismissed|all) with both claims and kind
    (supersede_candidate / scope_split / contradicts). Resolve with memory_conflict_resolve."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.conflicts import list_conflicts

        items = list_conflicts(get_db(), project, status=status, user=user, limit=limit)
        return _ok({"project": project, "status": status, "conflicts": items})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.CONFLICT_RESOLVE)
def memory_conflict_resolve(
    link_id: int,
    resolution: str,
    keep_id: int = 0,
    scope_newer: str = "",
    scope_older: str = "",
    reason: str = "",
) -> str:
    """Resolve a conflict (human decision).

    resolution=supersede: keep_id wins (default: newer claim); the other is superseded.
    resolution=scope_split: set scope_newer and/or scope_older so both claims stay valid.
    resolution=dismiss: not a real conflict; the link is dismissed.
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.conflicts import resolve_conflict

        result = resolve_conflict(
            get_db(),
            link_id,
            resolution=resolution,
            keep_id=keep_id,
            scope_newer=scope_newer,
            scope_older=scope_older,
            reason=reason,
            user=user,
        )
        return _ok(result)
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.EVAL_RUN)
def eval_question_save(
    project: str,
    question: str,
    expected_memory_ids: list[int] | None = None,
    expect_unknown: bool = False,
    tags: list[str] | None = None,
    question_id: int = 0,
) -> str:
    """Add (or update, with question_id) a golden eval question for the project.

    expected_memory_ids = memories a correct retrieval must return; or expect_unknown=true
    when the store should NOT know the answer ("I don't know" accuracy).
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.eval_lab import save_question

        return _ok(
            save_question(
                get_db(),
                project,
                question,
                expected_memory_ids=expected_memory_ids,
                expect_unknown=expect_unknown,
                tags=tags,
                question_id=question_id,
                user=user,
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.EVAL_READ)
def eval_question_list(project: str) -> str:
    """List golden eval questions for the project."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.eval_lab import list_questions

        return _ok({"project": project, "questions": list_questions(get_db(), project, user=user)})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.EVAL_RUN)
def eval_question_delete(question_id: int) -> str:
    """Delete a golden eval question."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.eval_lab import delete_question

        delete_question(get_db(), question_id, user=user)
        return _ok({"deleted": question_id})
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.EVAL_RUN)
def eval_run(project: str, ranker: str = "rrf", mode: str = "hybrid", k: int = 10) -> str:
    """Run all golden questions and store metrics: recall@1/3/5/10, precision@5, MRR,
    citation coverage, I-don't-know accuracy, latency, duplicate/contradiction/stale rates,
    auto-save precision. Compare ranker="rrf" vs "legacy" to validate ranking changes."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.eval_lab import run_eval

        return _ok(run_eval(get_db(), project, ranker=ranker, mode=mode, k=k, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.EVAL_READ)
def eval_run_list(project: str, limit: int = 20) -> str:
    """List recent eval runs (config + summary metrics) for the project."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.eval_lab import list_runs

        return _ok({"project": project, "runs": list_runs(get_db(), project, user=user, limit=limit)})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.OPS_REPROCESS)
def memory_reprocess(
    project: str = "",
    steps: list[str] | None = None,
    dry_run: bool = True,
) -> str:
    """super_admin only. Start a background job upgrading existing memories to the 2.0 claim
    model. project="" = all projects. steps (ordered): backfill, embeddings, llm_enrich,
    conflicts, quality (default: backfill, embeddings, conflicts). dry_run=true (default)
    counts changes without writing. llm_enrich costs one LLM call per active memory and never
    touches developer_confirmed rows; conflicts never auto-supersedes. Poll memory_reprocess_status."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence import reprocess

        job = reprocess.submit(get_db(), project, steps, dry_run=dry_run, user=user)
        return _ok({"job": job})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.OPS_REPROCESS)
def memory_reprocess_status(job_id: int = 0, cancel: bool = False, limit: int = 10) -> str:
    """super_admin only. job_id>0: progress + per-step summary for one reprocess job
    (cancel=true requests cancellation). job_id=0: list recent jobs."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence import reprocess

        db = get_db()
        if job_id:
            if cancel:
                return _ok({"job": reprocess.request_cancel(db, job_id, user=user)})
            return _ok({"job": reprocess.get_job(db, job_id, user=user)})
        return _ok({"jobs": reprocess.list_jobs(db, limit=limit, user=user)})
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_DELETE)
def memory_delete(memory_id: int) -> str:
    """Permanently delete a memory."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        deleted = get_db().delete(memory_id, user=user)
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    if not deleted:
        return _err(f"Memory {memory_id} not found")
    return _ok({"deleted": memory_id})


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_analyze(
    content: str,
    project: str,
    category: str,
    importance: int = 3,
    source: str = "ai_inferred",
    reason: str = "",
) -> str:
    """Propose via LLM/rules then apply_auto_safe (SAVE may commit live; else draft)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.memory import MemoryIntelligence

        outcome = MemoryIntelligence(get_db()).propose_with_auto_safe(
            content=content,
            project=project,
            category=category,
            importance=importance,
            source=source,
            reason=reason,
            user=user,
        )
        return _ok(outcome)
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_commit(
    content: str,
    project: str,
    category: str,
    action: str,
    importance: int = 3,
    source: str = "ai_inferred",
    reason: str = "",
    existing_memory_id: int = 0,
) -> str:
    """Commit an explicit action (SAVE/UPDATE/SUPERSEDE/IGNORE/REVIEW). Prefer memory_draft_confirm for drafts."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.memory import MemoryIntelligence

        result = MemoryIntelligence(get_db()).commit(
            content=content,
            project=project,
            category=category,
            action=action,
            importance=importance,
            source=source,
            reason=reason,
            existing_memory_id=existing_memory_id or None,
            user=user,
        )
        return _ok(result)
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_draft_list(
    project: str = "",
    status: str = "pending",
    limit: int = 50,
) -> str:
    """List memory drafts (pending review by default)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        drafts = get_db().list_memory_drafts(
            user, project=project, status=status, limit=limit
        )
        return _ok({"drafts": [d.to_dict() for d in drafts]})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_draft_get(draft_id: int) -> str:
    """Get one memory draft by id."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        draft = get_db().get_memory_draft(draft_id, user=user)
        if draft is None:
            return _err(f"Draft {draft_id} not found")
        return _ok(draft.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_draft_confirm(draft_id: int) -> str:
    """Confirm a pending draft → write live memory (SAVE/UPDATE/SUPERSEDE) or acknowledge IGNORE/REVIEW."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.memory import MemoryIntelligence

        return _ok(MemoryIntelligence(get_db()).confirm_draft(draft_id, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_draft_reject(draft_id: int) -> str:
    """Reject a pending draft (no memory write)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.memory import MemoryIntelligence

        return _ok(MemoryIntelligence(get_db()).reject_draft(draft_id, user=user).to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))

