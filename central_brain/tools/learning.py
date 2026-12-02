"""Learning and feedback MCP tools."""

from __future__ import annotations

from typing import Any

from central_brain.models import ForbiddenError, ValidationError
from central_brain.rbac import Permission, requires
from central_brain.tools.runtime import _err, _ok, _require_user, get_db, mcp


@mcp.tool()
@requires(Permission.MEMORY_WRITE)
def memory_feedback(
    memory_id: int,
    feedback: str,
    reason: str = "",
    correction_content: str = "",
) -> str:
    """Optional explicit feedback (useful|not_useful|incorrect|outdated|irrelevant). Never rewrites memory content."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.feedback import apply_memory_feedback

        return _ok(
            apply_memory_feedback(
                get_db(),
                memory_id=memory_id,
                feedback=feedback,
                reason=reason or "",
                correction_content=correction_content or "",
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
@requires(Permission.MEMORY_READ)
def memory_learning_status(project: str, evaluate: bool = False) -> str:
    """Learning status for a project. Set evaluate=true to run on-demand aggregation (may create pending proposals)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        db = get_db()
        from central_brain.intelligence.learning_policy import policy_snapshot

        payload: dict[str, Any] = {
            "policy": policy_snapshot(),
            "status": db.learning_status_counts(project, user=user),
            "active_policies": [
                p.to_dict() for p in db.list_active_learning_policies(project, user=user)
            ],
        }
        if evaluate:
            from central_brain.intelligence.learning_graph import run_learning_evaluate

            payload["evaluation"] = run_learning_evaluate(
                db=db, user=user, project=project
            )
            payload["status"] = db.learning_status_counts(project, user=user)
        return _ok(payload)
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_learning_proposals(project: str, status: str = "pending", limit: int = 50) -> str:
    """List learning proposals for a project (default pending)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        props = get_db().list_learning_proposals(
            project, status=status or "", limit=limit, user=user
        )
        return _ok({"project": project, "proposals": [p.to_dict() for p in props]})
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.MEMORY_READ)
def memory_learning_proposal_get(proposal_id: int) -> str:
    """Get one learning proposal by id."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        prop = get_db().get_learning_proposal(proposal_id, user=user)
        if prop is None:
            return _err(f"Proposal {proposal_id} not found")
        return _ok(prop.to_dict())
    except ForbiddenError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.LEARNING_APPROVE)
def memory_learning_proposal_approve(proposal_id: int) -> str:
    """Approve and apply a learning proposal (ranking/context/relationship policy — never memory content)."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.proposals import approve_learning_proposal

        return _ok(approve_learning_proposal(get_db(), proposal_id, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@requires(Permission.LEARNING_APPROVE)
def memory_learning_proposal_reject(proposal_id: int) -> str:
    """Reject a pending learning proposal."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.proposals import reject_learning_proposal

        return _ok(reject_learning_proposal(get_db(), proposal_id, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))



@mcp.tool()
@requires(Permission.LEARNING_APPROVE)
def memory_learning_proposal_replay(proposal_id: int) -> str:
    """Phase 13.5: run the space's golden eval with current vs proposed settings and attach the result
    (current vs proposed metrics, affected queries, expected benefit, regression risk). Approval needs a fresh,
    passing replay. Nothing is activated."""
    user = _require_user()
    if isinstance(user, str):
        return user
    try:
        from central_brain.intelligence.learning_replay import replay

        return _ok(replay(get_db(), proposal_id, user=user))
    except ForbiddenError as exc:
        return _err(str(exc))
    except KeyError as exc:
        return _err(str(exc).strip("'\""))
    except (ValidationError, ValueError) as exc:
        return _err(str(exc))
