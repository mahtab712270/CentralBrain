"""Extract, ingest, link, curate, prune, and reason MCP tools."""

from __future__ import annotations

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_extract(
    project: str,
    conversation: str,
    source: str = "conversation",
    session_id: str = "",
) -> str:
    """Extract durable MemoryCandidate list from conversation (no DB writes)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.graph import run_extract

        return _ok(
            run_extract(
                db=get_db(),
                user=user,
                project=project,
                conversation=conversation,
                source=source or "conversation",
                session_id=session_id or "",
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_ingest(
    project: str,
    conversation: str,
    source: str = "conversation",
    session_id: str = "",
) -> str:
    """Run Phase 4 LangGraph: extract → Phase 3 analyze → pending drafts (default draft_only)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.graph import run_ingest

        return _ok(
            run_ingest(
                db=get_db(),
                user=user,
                project=project,
                conversation=conversation,
                source=source or "conversation",
                session_id=session_id or "",
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_evaluate(memory_id: int) -> str:
    """Phase 5: explainable evaluation (freshness, consistency, usage, authority). Read-only."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.evaluation import MemoryEvaluator

        return _ok(MemoryEvaluator(get_db()).evaluate(memory_id, user=user).to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_link_create(
    from_memory_id: int,
    to_memory_id: int,
    relationship: str,
    confidence: float = 0.7,
    source: str = "developer_confirmed",
) -> str:
    """Create a validated memory relationship (same project only)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        link = get_db().create_memory_link(
            from_memory_id=from_memory_id,
            to_memory_id=to_memory_id,
            relationship=relationship,
            confidence=confidence,
            source=source,
            user=user,
        )
        return _ok(link.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_link_suggest(
    project: str,
    memory_ids: str = "",
    create: bool = False,
    limit: int = 30,
) -> str:
    """AI-propose memory links for a project. create=false returns suggestions only."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.link_suggest import suggest_memory_links

        ids: list[int] = []
        raw = (memory_ids or "").strip()
        if raw:
            for part in raw.replace(";", ",").split(","):
                part = part.strip()
                if part.isdigit():
                    ids.append(int(part))
        return _ok(
            suggest_memory_links(
                get_db(),
                project,
                user=user,
                memory_ids=ids or None,
                limit=limit,
                create=bool(create),
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.CONFLICT_RESOLVE)
def memory_ai_curate(
    content: str,
    project: str,
    category: str = "decision",
    importance: int = 4,
    preferred_action: str = "SUPERSEDE",
    existing_memory_id: int = 0,
) -> str:
    """LLM drafts UPDATE/SUPERSEDE replacement text as a pending draft (never live-commits)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.curator import curate_conflict_draft
        from central_brain.models import MemoryCandidate, confidence_for_source

        db = get_db()
        related = []
        eid = int(existing_memory_id) if existing_memory_id else None
        if eid:
            mem = db.get(eid)
            if mem is not None:
                related.append(
                    {
                        "id": mem.id,
                        "source": mem.source,
                        "category": mem.category,
                        "importance": mem.importance,
                        "content": mem.content,
                    }
                )
        else:
            hits = db.search(content, project=project, limit=8, user=user, mode="hybrid")
            related = [
                {
                    "id": m.id,
                    "source": m.source,
                    "category": m.category,
                    "importance": m.importance,
                    "content": m.content,
                }
                for m in hits
            ]
        cand = MemoryCandidate(
            content=content,
            project=project,
            category=category,
            importance=importance,
            confidence=confidence_for_source("ai_inferred"),
            source="ai_inferred",
            reason="memory_ai_curate",
            existing_memory_id=eid,
        )
        return _ok(
            curate_conflict_draft(
                db,
                candidate=cand,
                related=related,
                preferred_action=preferred_action or "SUPERSEDE",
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
@requires(Permission.CONFLICT_RESOLVE)
def memory_ai_audit(project: str, limit: int = 30, persist_drafts: bool = True) -> str:
    """LLM audits stale/conflict memories; creates pending UPDATE/SUPERSEDE/REVIEW drafts."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.curator import audit_project_memories

        return _ok(
            audit_project_memories(
                get_db(),
                project,
                user=user,
                limit=limit,
                persist_drafts=bool(persist_drafts),
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_DELETE)
def memory_prune(project: str, limit: int = 30, dry_run: bool = True) -> str:
    """List stale / low-value / conflicting memories as archive candidates.

    dry_run=True (default) is read-only. dry_run=False archives candidates
    (status=archived; never deletes). developer_confirmed and importance>=4 are
    never pruned. Restore with memory_update(memory_id, status="active").
    """
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.pruner import prune_project

        return _ok(
            prune_project(
                get_db(),
                project,
                user=user,
                limit=limit,
                dry_run=bool(dry_run),
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_DELETE)
def memory_link_delete(link_id: int) -> str:
    """Delete a memory relationship by id."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        get_db().delete_memory_link(link_id, user=user)
        return _ok({"deleted": link_id})
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_link_list(
    memory_id: int = 0,
    project: str = "",
    relationship: str = "",
    limit: int = 50,
) -> str:
    """List memory links for a memory and/or project."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        links = get_db().list_memory_links(
            memory_id=memory_id,
            project=project,
            relationship=relationship,
            user=user,
            limit=limit,
        )
        return _ok({"links": [link.to_dict() for link in links]})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_link_find(
    memory_id: int,
    depth: int = 1,
    limit: int = 20,
) -> str:
    """Bounded relationship expansion from a memory."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        pairs = get_db().find_related_memories(
            memory_id, depth=depth, limit=limit, user=user
        )
        return _ok(
            {
                "memory_id": memory_id,
                "related": [
                    {"memory": m.to_dict(), "link": link.to_dict()} for m, link in pairs
                ],
            }
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_reason(project: str, question: str) -> str:
    """Phase 5 cognitive reasoning (LangGraph). Read-only; never mutates memories."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.reasoner import run_reason

        return _ok(
            run_reason(
                db=get_db(),
                user=user,
                project=project,
                question=question,
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def search_engine(project: str, question: str) -> str:
    """Search Engine RAG: answer from Memories + Modules with citations; logs Q&A to DB."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.search_engine import run_search_engine

        return _ok(
            run_search_engine(
                db=get_db(),
                user=user,
                project=project,
                question=question,
                source="mcp",
            )
        )
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))

