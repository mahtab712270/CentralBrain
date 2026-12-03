"""Role-based access control (Phase 8).

One code-defined permission matrix for MCP tools, HTTP routes, and admin
actions. The database stores only roles (``users.role``) and per-project
roles (``user_projects.scope``: read=Viewer, write=Editor, admin=Project
admin); permissions live here so they are versioned and tested with the code.

Enforcement layers:

1. ``requires(...)`` on every MCP tool and ``protect_routes(...)`` on every
   HTTP route set the *required project scope* for the request.
2. ``Database.require_project_access`` (the DB-layer ACL that every
   project-scoped read/write already passes through) raises the needed scope
   to that value, which closes the 2.0 gap where read members could write.
3. Global permissions (user/token/project management, audit, ops) are checked
   from the role.

``CENTRALBRAIN_RBAC_MODE``: ``enforce`` (default) denies; ``shadow`` records
``rbac.would_deny`` in ``audit_log`` and allows anything the pre-RBAC 2.0
rules allowed. Project membership itself and super_admin-only operations are
always enforced, exactly as in 2.0.
"""

from __future__ import annotations

import functools
import inspect
import logging
import os
from contextvars import ContextVar
from enum import Enum
from typing import Any, Callable, Optional

from central_brain.models import SCOPE_RANK, ForbiddenError, User

logger = logging.getLogger(__name__)

ROLE_SUPER_ADMIN = "super_admin"
ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLE_SERVICE = "service"
GLOBAL_ROLES = (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_USER, ROLE_SERVICE)

PROJECT_ROLE_LABELS = {"read": "Viewer", "write": "Editor", "admin": "Project admin"}
SERVICE_MAX_SCOPE = "write"
SERVICE_TOKEN_TTL_DAYS = 90

MODES = ("shadow", "enforce")


class Permission(str, Enum):
    MEMORY_READ = "memory.read"
    MEMORY_WRITE = "memory.write"
    MEMORY_DELETE = "memory.delete"
    MODULE_READ = "module.read"
    MODULE_WRITE = "module.write"
    MODULE_DELETE = "module.delete"
    CONFLICT_RESOLVE = "conflict.resolve"
    LEARNING_APPROVE = "learning.approve"
    EVAL_READ = "eval.read"
    EVAL_RUN = "eval.run"
    PROJECT_MEMBERS = "project.members"
    PROJECT_MANAGE = "project.manage"
    USER_MANAGE = "user.manage"
    TEAM_MANAGE = "team.manage"
    USER_MANAGE_SUPER = "user.manage_super"
    TOKEN_SELF = "token.self"
    TOKEN_MANAGE = "token.manage"
    AUDIT_VIEW = "audit.view"
    OPS_REPROCESS = "ops.reprocess"
    OPS_BACKUP = "ops.backup"
    UI_LOGIN = "ui.login"
    PUBLIC = "public"
    AUTHENTICATED = "authenticated"


P = Permission

# Project-scoped permissions -> minimum project role (scope) required.
PROJECT_SCOPE: dict[Permission, str] = {
    P.MEMORY_READ: "read",
    P.MODULE_READ: "read",
    P.EVAL_READ: "read",
    P.MEMORY_WRITE: "write",
    P.MODULE_WRITE: "write",
    P.EVAL_RUN: "write",
    P.MEMORY_DELETE: "admin",
    P.MODULE_DELETE: "admin",
    P.CONFLICT_RESOLVE: "admin",
    P.LEARNING_APPROVE: "admin",
    P.PROJECT_MEMBERS: "admin",
}

# Global permissions -> roles that hold them everywhere.
GLOBAL_GRANTS: dict[Permission, frozenset[str]] = {
    P.PROJECT_MANAGE: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN}),
    P.PROJECT_MEMBERS: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN}),
    P.USER_MANAGE: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN}),
    P.TEAM_MANAGE: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN}),
    P.USER_MANAGE_SUPER: frozenset({ROLE_SUPER_ADMIN}),
    P.TOKEN_MANAGE: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN}),
    P.TOKEN_SELF: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_USER}),
    P.AUDIT_VIEW: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN}),
    P.OPS_REPROCESS: frozenset({ROLE_SUPER_ADMIN}),
    P.OPS_BACKUP: frozenset({ROLE_SUPER_ADMIN}),
    P.UI_LOGIN: frozenset({ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_USER}),
}

# Every MCP tool must appear here (tests/test_rbac.py enforces it).
TOOL_PERMISSIONS: dict[str, Permission] = {
    # read
    "memory_context": P.MEMORY_READ,
    "memory_search": P.MEMORY_READ,
    "memory_history": P.MEMORY_READ,
    "memory_conflicts": P.MEMORY_READ,
    "memory_draft_list": P.MEMORY_READ,
    "memory_draft_get": P.MEMORY_READ,
    "memory_link_list": P.MEMORY_READ,
    "memory_link_find": P.MEMORY_READ,
    "memory_evaluate": P.MEMORY_READ,
    "memory_reason": P.MEMORY_READ,
    "search_engine": P.MEMORY_READ,
    "memory_learning_status": P.MEMORY_READ,
    "memory_learning_proposals": P.MEMORY_READ,
    "memory_learning_proposal_get": P.MEMORY_READ,
    "module_list": P.MODULE_READ,
    "module_search": P.MODULE_READ,
    "module_get": P.MODULE_READ,
    "module_plan": P.MODULE_READ,
    "eval_question_list": P.EVAL_READ,
    "eval_run_list": P.EVAL_READ,
    # Phase 11.2 bot tools
    "whoami": P.AUTHENTICATED,
    "team_list": P.AUTHENTICATED,
    "agent_context": P.MEMORY_READ,
    "memory_promote": P.MEMORY_READ,
    # Phase 11.6
    "company_ask": P.MEMORY_READ,
    "client_record": P.MEMORY_READ,
    "people_search": P.MEMORY_READ,
    "people_get": P.MEMORY_READ,
    "decisions_search": P.MEMORY_READ,
    "decisions_get": P.MEMORY_READ,
    "decisions_save": P.MEMORY_WRITE,
    "meetings_search": P.MEMORY_READ,
    "meetings_get": P.MEMORY_READ,
    "meetings_ingest": P.MEMORY_WRITE,
    "playbooks_search": P.MEMORY_READ,
    "playbooks_get": P.MEMORY_READ,
    "playbooks_save": P.MEMORY_WRITE,
    "notifications_list": P.MEMORY_READ,
    "notifications_mark_read": P.MEMORY_READ,
    # Phase 12.3 code graph (read; the space ACL is checked per call)
    "code_search": P.MEMORY_READ,
    "code_entity_get": P.MEMORY_READ,
    "code_graph_query": P.MEMORY_READ,
    "code_impact": P.MEMORY_READ,
    "code_changes": P.MEMORY_READ,
    "code_source_status": P.MEMORY_READ,
    "code_communities": P.MEMORY_READ,
    "code_god_nodes": P.MEMORY_READ,
    "code_endpoints": P.MEMORY_READ,
    "code_path": P.MEMORY_READ,
    "memory_code_links": P.MEMORY_READ,
    "code_link_suggest": P.MEMORY_READ,
    "code_stale_links": P.MEMORY_READ,
    # write (Editor)
    "memory_save": P.MEMORY_WRITE,
    "task_start": P.AUTHENTICATED,
    "task_get": P.AUTHENTICATED,
    "task_list": P.AUTHENTICATED,
    "task_cancel": P.AUTHENTICATED,
    "memory_admission_check": P.MEMORY_WRITE,
    "memory_code_link": P.MEMORY_WRITE,
    "memory_code_unlink": P.MEMORY_WRITE,
    "memory_update": P.MEMORY_WRITE,
    "memory_supersede": P.MEMORY_WRITE,
    "memory_verify": P.MEMORY_WRITE,
    "memory_analyze": P.MEMORY_WRITE,
    "memory_commit": P.MEMORY_WRITE,
    "memory_extract": P.MEMORY_WRITE,
    "memory_ingest": P.MEMORY_WRITE,
    "memory_draft_confirm": P.MEMORY_WRITE,
    "memory_draft_reject": P.MEMORY_WRITE,
    "memory_feedback": P.MEMORY_WRITE,
    "memory_link_create": P.MEMORY_WRITE,
    "memory_link_suggest": P.MEMORY_WRITE,
    "module_save": P.MODULE_WRITE,
    "module_update": P.MODULE_WRITE,
    "module_file_save": P.MODULE_WRITE,
    "eval_question_save": P.EVAL_RUN,
    "eval_question_delete": P.EVAL_RUN,
    "eval_run": P.EVAL_RUN,
    # delete / review (Project admin)
    "memory_delete": P.MEMORY_DELETE,
    "memory_link_delete": P.MEMORY_DELETE,
    "memory_prune": P.MEMORY_DELETE,
    "module_delete": P.MODULE_DELETE,
    "module_file_delete": P.MODULE_DELETE,
    "memory_conflict_resolve": P.CONFLICT_RESOLVE,
    "memory_ai_curate": P.CONFLICT_RESOLVE,
    "memory_ai_audit": P.CONFLICT_RESOLVE,
    "memory_learning_proposal_approve": P.LEARNING_APPROVE,
    "memory_learning_proposal_reject": P.LEARNING_APPROVE,
    "memory_learning_proposal_replay": P.LEARNING_APPROVE,
    "module_manifest_get": P.MODULE_READ,
    "module_manifest_save": P.MODULE_WRITE,
    "module_compat_check": P.MODULE_READ,
    # ops (super_admin; tools also check internally)
    "memory_reprocess": P.OPS_REPROCESS,
    "memory_reprocess_status": P.OPS_REPROCESS,
}

# Every HTTP endpoint (by handler name) must appear here.
ENDPOINT_PERMISSIONS: dict[str, Permission] = {
    "health": P.PUBLIC,
    "live": P.PUBLIC,
    "ready": P.PUBLIC,
    "metrics": P.PUBLIC,
    "login_get": P.PUBLIC,
    "login_post": P.PUBLIC,
    "logout": P.PUBLIC,
    "root_redirect": P.AUTHENTICATED,
    "legacy_new": P.AUTHENTICATED,
    "legacy_memory": P.AUTHENTICATED,
    "legacy_admin": P.AUTHENTICATED,
    # stats / audit (handler also allows project admins for their project)
    "search_stats_get": P.AUTHENTICATED,
    "api_admin_search_stats": P.AUTHENTICATED,
    "api_admin_search_logs_datatable": P.AUTHENTICATED,
    "api_admin_top_queries_datatable": P.AUTHENTICATED,
    "api_admin_llm_usage_datatable": P.AUTHENTICATED,
    "audit_get": P.AUTHENTICATED,
    "api_audit": P.AUTHENTICATED,
    # ops
    "api_admin_reprocess_list": P.OPS_REPROCESS,
    "api_admin_reprocess_create": P.OPS_REPROCESS,
    "api_admin_reprocess_get": P.OPS_REPROCESS,
    "api_admin_reprocess_cancel": P.OPS_REPROCESS,
    "api_admin_reprocess_resume": P.OPS_REPROCESS,
    # memories (read)
    "memories_index": P.MEMORY_READ,
    "memories_new_get": P.MEMORY_READ,
    "memories_analyze_get": P.MEMORY_READ,
    "memories_drafts_index": P.MEMORY_READ,
    "memories_drafts_show": P.MEMORY_READ,
    "memories_conversation": P.MEMORY_READ,
    "cognitive_get": P.MEMORY_READ,
    "cognitive_reason_post": P.MEMORY_READ,
    "learning_get": P.MEMORY_READ,
    "learning_evaluate_post": P.MEMORY_READ,
    "memories_show": P.MEMORY_READ,
    "memories_edit_get": P.MEMORY_READ,
    "search_page": P.MEMORY_READ,
    "api_context": P.MEMORY_READ,
    "api_memories_datatable": P.MEMORY_READ,
    "api_cognitive_graph": P.MEMORY_READ,
    "api_search": P.MEMORY_READ,
    "api_memory_reason": P.MEMORY_READ,
    "api_memory_evaluate": P.MEMORY_READ,
    "api_memory_drafts_list": P.MEMORY_READ,
    "api_memory_draft_get": P.MEMORY_READ,
    "memory_auto_claims_status": P.MEMORY_READ,
    "search_engine_get": P.MEMORY_READ,
    "api_search_engine": P.MEMORY_READ,
    "api_search_engine_stream": P.MEMORY_READ,
    "api_search_engine_history": P.MEMORY_READ,
    "api_search_engine_memory": P.MEMORY_READ,
    "api_search_engine_module": P.MEMORY_READ,
    "api_search_engine_log": P.MEMORY_READ,
    "api_search_engine_brain": P.MEMORY_READ,
    # memories (write)
    "memories_new_post": P.MEMORY_WRITE,
    "memories_analyze_post": P.MEMORY_WRITE,
    "memories_drafts_confirm": P.MEMORY_WRITE,
    "memories_drafts_reject": P.MEMORY_WRITE,
    "memories_conversation_extract": P.MEMORY_WRITE,
    "memories_conversation_ingest": P.MEMORY_WRITE,
    "memories_feedback_post": P.MEMORY_WRITE,
    "memories_update": P.MEMORY_WRITE,
    "memories_supersede": P.MEMORY_WRITE,
    "memory_verify_post": P.MEMORY_WRITE,
    "memory_auto_claims_post": P.MEMORY_WRITE,
    "api_save": P.MEMORY_WRITE,
    "api_admission_check": P.MEMORY_WRITE,
    "api_tasks": P.AUTHENTICATED,
    "api_task": P.AUTHENTICATED,
    "api_memory_analyze": P.MEMORY_WRITE,
    "api_memory_extract": P.MEMORY_WRITE,
    "api_memory_ingest": P.MEMORY_WRITE,
    "api_memory_feedback": P.MEMORY_WRITE,
    "api_memory_commit": P.MEMORY_WRITE,
    "api_memory_draft_confirm": P.MEMORY_WRITE,
    "api_memory_draft_reject": P.MEMORY_WRITE,
    "api_update": P.MEMORY_WRITE,
    "api_supersede": P.MEMORY_WRITE,
    # memories (delete / review)
    "memories_delete": P.MEMORY_DELETE,
    "api_delete": P.MEMORY_DELETE,
    "memory_conflict_resolve_post": P.CONFLICT_RESOLVE,
    "learning_proposal_approve": P.LEARNING_APPROVE,
    "learning_proposal_replay": P.LEARNING_APPROVE,
    "learning_proposal_reject": P.LEARNING_APPROVE,
    # eval
    "eval_get": P.EVAL_READ,
    "eval_question_post": P.EVAL_RUN,
    "eval_question_delete_post": P.EVAL_RUN,
    "eval_run_post": P.EVAL_RUN,
    # modules
    "modules_index": P.MODULE_READ,
    "modules_new_get": P.MODULE_READ,
    "modules_show": P.MODULE_READ,
    "modules_edit_get": P.MODULE_READ,
    "modules_export_zip": P.MODULE_READ,
    "files_new_get": P.MODULE_READ,
    "files_edit_get": P.MODULE_READ,
    "files_download": P.MODULE_READ,
    "api_modules_list": P.MODULE_READ,
    "api_modules_datatable": P.MODULE_READ,
    "api_modules_get": P.MODULE_READ,
    "api_modules_export": P.MODULE_READ,
    "api_module_file_get": P.MODULE_READ,
    "modules_new_post": P.MODULE_WRITE,
    "modules_update": P.MODULE_WRITE,
    "files_new_post": P.MODULE_WRITE,
    "files_update": P.MODULE_WRITE,
    "api_modules_create": P.MODULE_WRITE,
    "api_modules_update": P.MODULE_WRITE,
    "api_module_file_save": P.MODULE_WRITE,
    "modules_delete": P.MODULE_DELETE,
    "files_delete": P.MODULE_DELETE,
    "api_modules_delete": P.MODULE_DELETE,
    "api_module_file_delete": P.MODULE_DELETE,
    # users / tokens (handlers add super_admin-target guards)
    "users_index": P.USER_MANAGE,
    "users_new_get": P.USER_MANAGE,
    "users_new_post": P.USER_MANAGE,
    "users_show": P.USER_MANAGE,
    "users_update": P.USER_MANAGE,
    "users_assign": P.USER_MANAGE,
    "users_unassign": P.USER_MANAGE,
    "users_regen": P.TOKEN_MANAGE,
    "users_status": P.USER_MANAGE,
    "users_role": P.USER_MANAGE,
    "users_revoke": P.TOKEN_MANAGE,
    # Phase 10 admin / self-service screens
    "users_expiry": P.TOKEN_MANAGE,
    "admin_tokens_get": P.TOKEN_MANAGE,
    "admin_memberships_get": P.USER_MANAGE,
    "admin_roles_get": P.USER_MANAGE,
    "account_get": P.AUTHENTICATED,
    "account_token_rotate": P.TOKEN_SELF,
    "my_projects_get": P.AUTHENTICATED,
    # projects (handlers allow project admins where documented)
    "projects_index": P.AUTHENTICATED,
    "projects_show": P.AUTHENTICATED,
    "projects_new_get": P.PROJECT_MANAGE,
    "projects_new_post": P.PROJECT_MANAGE,
    "projects_update": P.AUTHENTICATED,
    "projects_delete": P.PROJECT_MANAGE,
    "projects_assign_user": P.AUTHENTICATED,
    "projects_member_remove": P.AUTHENTICATED,
    "api_project_members": P.AUTHENTICATED,
    # Phase 11.1 teams + spaces (handlers re-check: org admin, or lead of that team)
    "admin_teams_get": P.AUTHENTICATED,
    "admin_teams_post": P.TEAM_MANAGE,
    "admin_teams_seed": P.TEAM_MANAGE,
    "teams_show": P.AUTHENTICATED,
    "teams_member_add": P.AUTHENTICATED,
    "teams_member_remove": P.AUTHENTICATED,
    "teams_grant_set": P.TEAM_MANAGE,
    "teams_grant_remove": P.TEAM_MANAGE,
    "teams_delete": P.TEAM_MANAGE,
    "projects_kind_set": P.PROJECT_MANAGE,
    # promote: read on the source and Editor on the target are checked in the DB layer
    "memories_promote": P.AUTHENTICATED,
    "api_memory_promote": P.AUTHENTICATED,
    # Phase 11.2 bots (handlers re-check: org admin or the bot's responsible person)
    "admin_bots_get": P.AUTHENTICATED,
    "admin_bots_rotate": P.AUTHENTICATED,
    "admin_bots_quarantine": P.AUTHENTICATED,
    "admin_bots_release": P.AUTHENTICATED,
    "admin_bots_new_get": P.USER_MANAGE,
    "admin_bots_new_post": P.USER_MANAGE,
    "admin_bots_limits": P.USER_MANAGE,
    "admin_bots_register": P.USER_MANAGE,
    # Phase 11.3 connectors (handlers re-check: admin or the target space's Project admin)
    "admin_connectors_get": P.AUTHENTICATED,
    "admin_connectors_post": P.PROJECT_MANAGE,
    "connectors_show": P.AUTHENTICATED,
    "connectors_sync": P.AUTHENTICATED,
    "connectors_pause": P.AUTHENTICATED,
    "connectors_resume": P.AUTHENTICATED,
    "connectors_delete": P.PROJECT_MANAGE,
    # Phase 11.5 governance (handlers re-check: admin or the space's Project admin; delete admins only)
    "admin_governance_get": P.AUTHENTICATED,
    "governance_show": P.AUTHENTICATED,
    "governance_policy": P.AUTHENTICATED,
    "governance_retention": P.AUTHENTICATED,
    "governance_export": P.AUTHENTICATED,
    "governance_access_csv": P.AUTHENTICATED,
    "governance_delete": P.PROJECT_MANAGE,
    # Phase 11.6 company Q&A + client records (handlers re-check space access / edit rights)
    "api_ask": P.MEMORY_READ,
    "ask_page": P.AUTHENTICATED,
    "clients_list": P.AUTHENTICATED,
    "clients_show": P.AUTHENTICATED,
    "clients_save": P.AUTHENTICATED,
    "api_clients_list": P.MEMORY_READ,
    "api_client_get": P.MEMORY_READ,
    "people_list": P.AUTHENTICATED,
    "people_new": P.AUTHENTICATED,
    "people_show": P.AUTHENTICATED,
    "api_people_list": P.MEMORY_READ,
    "api_people_get": P.MEMORY_READ,
    "api_people_create": P.MEMORY_WRITE,
    "api_people_save": P.MEMORY_WRITE,
    "decisions_list": P.AUTHENTICATED,
    "decisions_new": P.AUTHENTICATED,
    "decisions_show": P.AUTHENTICATED,
    "api_decisions_list": P.MEMORY_READ,
    "api_decisions_get": P.MEMORY_READ,
    "api_decisions_create": P.MEMORY_WRITE,
    "api_decisions_save": P.MEMORY_WRITE,
    "meetings_list": P.AUTHENTICATED,
    "meetings_new": P.AUTHENTICATED,
    "meetings_show": P.AUTHENTICATED,
    "meeting_item_decision": P.AUTHENTICATED,
    "api_meetings_list": P.MEMORY_READ,
    "api_meetings_get": P.MEMORY_READ,
    "api_meetings_create": P.MEMORY_WRITE,
    "api_meeting_item_decision": P.MEMORY_WRITE,
    "playbooks_list": P.AUTHENTICATED,
    "playbooks_new": P.AUTHENTICATED,
    "playbooks_show": P.AUTHENTICATED,
    "playbooks_publish": P.AUTHENTICATED,
    "playbooks_retire": P.AUTHENTICATED,
    "api_playbooks_list": P.MEMORY_READ,
    "api_playbooks_get": P.MEMORY_READ,
    "api_playbooks_create": P.MEMORY_WRITE,
    "api_playbooks_save": P.MEMORY_WRITE,
    "api_playbooks_publish": P.MEMORY_WRITE,
    "api_playbooks_retire": P.MEMORY_WRITE,
    "notifications_page": P.AUTHENTICATED,
    "notification_read": P.AUTHENTICATED,
    "notifications_read_all": P.AUTHENTICATED,
    "api_notifications_list": P.AUTHENTICATED,
    "api_notification_read": P.AUTHENTICATED,
    "api_notifications_read_all": P.AUTHENTICATED,
    # 4.5.0 analytics: handler enforces org admin (403 otherwise)
    "analytics_page": P.AUTHENTICATED,
    "api_analytics": P.AUTHENTICATED,
    # 4.6.0 SSO: login/callback are public (404 unless enabled); status is org-admin only in handler
    "sso_login": P.PUBLIC,
    "sso_callback": P.PUBLIC,
    "api_sso_status": P.AUTHENTICATED,
    # Phase 12.1 code graph (handlers re-check the space: write to ingest, read for status)
    "api_code_ingest": P.MEMORY_WRITE,
    "api_code_status": P.MEMORY_READ,
    "api_code_search": P.MEMORY_READ,
    "api_code_space_search": P.MEMORY_READ,
    "api_code_entity": P.MEMORY_READ,
    "api_code_neighbors": P.MEMORY_READ,
    "api_code_impact": P.MEMORY_READ,
    "api_code_changes": P.MEMORY_READ,
    "api_code_communities": P.MEMORY_READ,
    "api_code_god_nodes": P.MEMORY_READ,
    "api_code_endpoints": P.MEMORY_READ,
    "api_code_path": P.MEMORY_READ,
    "api_code_space_path": P.MEMORY_READ,
    "api_code_stale_links": P.MEMORY_READ,
    "api_memory_code_links": P.MEMORY_READ,
    "api_memory_code_suggest": P.MEMORY_READ,
    "api_memory_code_link": P.MEMORY_WRITE,
    "api_memory_code_unlink": P.MEMORY_WRITE,
    "code_home": P.AUTHENTICATED,
    "code_space_page": P.AUTHENTICATED,
    "code_entity_page": P.AUTHENTICATED,
    "code_entity_link_form": P.AUTHENTICATED,
    "code_path_page": P.AUTHENTICATED,
}

# --- request context -----------------------------------------------------

_required_scope: ContextVar[str] = ContextVar("rbac_required_scope", default="read")
_current_permission: ContextVar[Optional[str]] = ContextVar(
    "rbac_current_permission", default=None
)


# Phase 11.2: how a write arrived (mcp / api / ui), stamped on memories.created_via.
_via: ContextVar[Optional[str]] = ContextVar("rbac_created_via", default=None)
# Phase 11.2: per-bot limits / tool allow-list hook (registered by the server).
_bot_guard: Callable[..., None] | None = None
BOT_ALWAYS_ALLOWED = frozenset({"whoami"})


def current_via() -> Optional[str]:
    return _via.get()


def set_via(value: Optional[str]) -> Any:
    return _via.set(value)


def set_bot_guard(guard: Callable[..., None] | None) -> None:
    """Register ``guard(user, perm, name, surface)``; it raises ForbiddenError when over limit."""
    global _bot_guard
    _bot_guard = guard


def run_bot_guard(user: User | None, perm: Permission, name: str, surface: str) -> None:
    if user is None or not user.is_service or _bot_guard is None or name in BOT_ALWAYS_ALLOWED:
        return
    _bot_guard(user, perm, name, surface)


def mode() -> str:
    raw = (os.environ.get("CENTRALBRAIN_RBAC_MODE") or "enforce").strip().lower()
    return raw if raw in MODES else "enforce"


def is_shadow() -> bool:
    return mode() == "shadow"


def required_scope() -> str:
    return _required_scope.get()


def current_permission() -> Optional[str]:
    return _current_permission.get()


def max_scope(a: str, b: str) -> str:
    return a if SCOPE_RANK.get(a, 0) >= SCOPE_RANK.get(b, 0) else b


def has_global(user: User | None, perm: Permission) -> bool:
    if user is None:
        return False
    return user.role in GLOBAL_GRANTS.get(perm, frozenset())


def legacy_allowed(user: User | None, perm: Permission) -> bool:
    """What CentralBrain 2.0 allowed, used only to decide shadow-mode passes."""
    if user is None:
        return False
    if perm in (P.OPS_REPROCESS, P.OPS_BACKUP, P.USER_MANAGE_SUPER):
        return user.is_super_admin
    if perm in (P.USER_MANAGE, P.TOKEN_MANAGE, P.AUDIT_VIEW, P.PROJECT_MANAGE, P.TEAM_MANAGE):
        return user.is_super_admin
    return True


def effective_project_scope(user: User, granted: str | None) -> str | None:
    """Cap a service account's project role at Editor."""
    if granted is None:
        return None
    if user.is_service and SCOPE_RANK.get(granted, 0) > SCOPE_RANK[SERVICE_MAX_SCOPE]:
        return SERVICE_MAX_SCOPE
    return granted


_audit_sink: Callable[..., None] | None = None
_recent: dict[tuple[Any, ...], float] = {}
_RECENT_WINDOW_SEC = 60.0


def _recently_recorded(key: tuple[Any, ...]) -> bool:
    """Suppress identical denial records within a short window (one request
    can pass the DB ACL many times)."""
    import time

    now = time.monotonic()
    last = _recent.get(key)
    if last is not None and now - last < _RECENT_WINDOW_SEC:
        return True
    if len(_recent) > 2048:
        _recent.clear()
    _recent[key] = now
    return False


def reset_denial_cache() -> None:
    _recent.clear()


def set_audit_sink(sink: Callable[..., None] | None) -> None:
    """Register ``Database.write_audit`` (or a test double)."""
    global _audit_sink
    _audit_sink = sink


def record_denial(
    user: User | None,
    *,
    permission: str,
    project: str = "",
    reason: str = "",
    allowed: bool,
) -> None:
    action = "rbac.would_deny" if allowed else "rbac.denied"
    if _recently_recorded((action, getattr(user, "id", None), permission, project)):
        return
    detail = {
        "permission": permission,
        "mode": mode(),
        "reason": reason,
        "role": getattr(user, "role", ""),
    }
    logger.info(
        "%s user=%s permission=%s project=%s reason=%s",
        action,
        getattr(user, "username", ""),
        permission,
        project,
        reason,
    )
    sink = _audit_sink
    if sink is None:
        return
    try:
        sink(action=action, user=user, project=project, target_type="permission",
             target_id=permission, detail=detail)
    except Exception:  # noqa: BLE001 - audit is fail-open
        logger.warning("rbac audit write failed", exc_info=True)


def check_global(user: User | None, perm: Permission) -> None:
    """Raise ForbiddenError unless ``user`` holds global ``perm``.

    In shadow mode a denial that 2.0 would have allowed is logged and passed.
    """
    if has_global(user, perm):
        return
    if is_shadow() and legacy_allowed(user, perm):
        record_denial(user, permission=perm.value, reason="role", allowed=True)
        return
    record_denial(user, permission=perm.value, reason="role", allowed=False)
    raise ForbiddenError(f"Forbidden: {perm.value}")


def check_service_surface(user: User | None, perm: Permission) -> None:
    """Service accounts may not hold global (admin/ops) permissions."""
    if user is not None and user.is_service and perm in GLOBAL_GRANTS and perm not in PROJECT_SCOPE:
        record_denial(user, permission=perm.value, reason="service", allowed=False)
        raise ForbiddenError(f"Forbidden: {perm.value} (service account)")


class _Scope:
    """Set the required project scope and permission for the current call."""

    def __init__(self, perm: Permission) -> None:
        self.perm = perm
        self._tokens: tuple[Any, Any] | None = None

    def __enter__(self) -> "_Scope":
        scope = PROJECT_SCOPE.get(self.perm, "read")
        self._tokens = (
            _required_scope.set(scope),
            _current_permission.set(self.perm.value),
        )
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._tokens is not None:
            _required_scope.reset(self._tokens[0])
            _current_permission.reset(self._tokens[1])


def scope_for(perm: Permission) -> _Scope:
    return _Scope(perm)


def _forbidden_json(message: str) -> str:
    import json

    return json.dumps({"error": message})


def requires(perm: Permission) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator for MCP tools: declare and enforce the tool's permission."""

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        TOOL_PERMISSIONS.setdefault(fn.__name__, perm)

        def _precheck() -> str | None:
            from central_brain.auth import get_current_user

            user = get_current_user()
            if user is None:
                return None  # the tool reports Unauthorized itself
            try:
                check_service_surface(user, perm)
                if perm in GLOBAL_GRANTS and perm not in PROJECT_SCOPE:
                    check_global(user, perm)
                run_bot_guard(user, perm, fn.__name__, "mcp")
            except ForbiddenError as exc:
                return _forbidden_json(str(exc))
            return None

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def awrapper(*args: Any, **kwargs: Any) -> Any:
                denied = _precheck()
                if denied:
                    return denied
                via = set_via("mcp")
                try:
                    with scope_for(perm):
                        return await fn(*args, **kwargs)
                finally:
                    _via.reset(via)

            awrapper.__rbac_permission__ = perm  # type: ignore[attr-defined]
            return awrapper

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            denied = _precheck()
            if denied:
                return denied
            via = set_via("mcp")
            try:
                with scope_for(perm):
                    return fn(*args, **kwargs)
            finally:
                _via.reset(via)

        wrapper.__rbac_permission__ = perm  # type: ignore[attr-defined]
        return wrapper

    return decorate


def protect_routes(routes: list[Any], *, strict: bool = True) -> list[Any]:
    """Wrap every Starlette ``Route`` endpoint with its declared permission.

    Core routes (``strict=True``) must be listed in ``ENDPOINT_PERMISSIONS``;
    an unknown endpoint raises at startup so a new route cannot ship
    undeclared. Capability routes (``strict=False``) may declare
    ``__rbac_permission__`` on the endpoint and otherwise default to
    ``authenticated``.
    """
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse, Response
    from starlette.routing import Route

    out: list[Any] = []
    for route in routes:
        if not isinstance(route, Route):
            out.append(route)
            continue
        name = getattr(route.endpoint, "__name__", "")
        declared = getattr(route.endpoint, "__rbac_permission__", None)
        if name in ENDPOINT_PERMISSIONS:
            perm = ENDPOINT_PERMISSIONS[name]
        elif isinstance(declared, Permission):
            perm = declared
        elif strict:
            raise RuntimeError(f"RBAC: endpoint '{name}' ({route.path}) has no permission")
        else:
            perm = P.AUTHENTICATED
        if perm is P.PUBLIC:
            out.append(route)
            continue
        original = route.endpoint
        is_async = inspect.iscoroutinefunction(original)

        def make(orig: Callable[..., Any], p: Permission, async_: bool) -> Callable[..., Any]:
            async def endpoint(request: Request) -> Response:
                user = getattr(request.state, "user", None)
                if user is not None:
                    try:
                        check_service_surface(user, p)
                        if p in GLOBAL_GRANTS and p not in PROJECT_SCOPE:
                            check_global(user, p)
                        run_bot_guard(user, p, getattr(orig, "__name__", ""), "http")
                    except ForbiddenError as exc:
                        if "text/html" in request.headers.get("accept", ""):
                            return HTMLResponse(
                                f'<div class="alert alert-danger">{exc}</div>', status_code=403
                            )
                        return JSONResponse({"error": str(exc)}, status_code=403)
                via = set_via("api" if request.url.path.startswith("/api") else "ui")
                try:
                    with scope_for(p):
                        if async_:
                            return await orig(request)
                        return await run_in_threadpool(orig, request)
                finally:
                    _via.reset(via)

            endpoint.__name__ = getattr(orig, "__name__", "endpoint")
            endpoint.__rbac_permission__ = p  # type: ignore[attr-defined]
            return endpoint

        out.append(
            Route(
                route.path,
                make(original, perm, is_async),
                methods=sorted((route.methods or set()) - {"HEAD"}) or None,
                name=route.name,
                include_in_schema=route.include_in_schema,
            )
        )
    return out


def describe_matrix() -> list[dict[str, Any]]:
    """Rows for docs and the CLI: permission, project scope, global roles."""
    rows = []
    for perm in Permission:
        if perm in (P.PUBLIC, P.AUTHENTICATED):
            continue
        rows.append(
            {
                "permission": perm.value,
                "project_role": PROJECT_ROLE_LABELS.get(PROJECT_SCOPE.get(perm, ""), ""),
                "global_roles": sorted(GLOBAL_GRANTS.get(perm, frozenset())),
            }
        )
    return rows
