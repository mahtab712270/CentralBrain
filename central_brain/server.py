"""CentralBrain: localhost HTTP MCP server + simple web UI."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

import uvicorn
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Route

from central_brain.auth import BearerAuthMiddleware
from central_brain.capabilities.registry import contributed_routes
from central_brain.db.database import Database
from central_brain.runtime.middleware import RuntimeMiddleware
from central_brain.tools.ai import (  # noqa: F401
    memory_ai_audit,
    memory_ai_curate,
    memory_evaluate,
    memory_extract,
    memory_ingest,
    memory_link_create,
    memory_link_delete,
    memory_link_find,
    memory_link_list,
    memory_link_suggest,
    memory_prune,
    memory_reason,
    search_engine,
)
from central_brain.tools.bots import (  # noqa: F401
    agent_context,
    memory_promote,
    team_list,
    whoami,
)
from central_brain.tools.code import (  # noqa: F401
    code_changes,
    code_communities,
    code_endpoints,
    code_entity_get,
    code_god_nodes,
    code_graph_query,
    code_impact,
    code_link_suggest,
    code_search,
    code_source_status,
    code_stale_links,
    memory_code_link,
    memory_code_links,
    memory_code_unlink,
)
from central_brain.tools.company import (  # noqa: F401
    client_record,
    company_ask,
)
from central_brain.tools.decisions import (  # noqa: F401
    decisions_get,
    decisions_save,
    decisions_search,
)
from central_brain.tools.learning import (  # noqa: F401
    memory_feedback,
    memory_learning_proposal_approve,
    memory_learning_proposal_get,
    memory_learning_proposal_reject,
    memory_learning_proposal_replay,
    memory_learning_proposals,
    memory_learning_status,
)
from central_brain.tools.mcp_extras import (  # noqa: F401
    task_cancel,
    task_get,
    task_list,
    task_start,
)
from central_brain.tools.meetings import (  # noqa: F401
    meetings_get,
    meetings_ingest,
    meetings_search,
)
from central_brain.tools.memory import (  # noqa: F401
    eval_question_delete,
    eval_question_list,
    eval_question_save,
    eval_run,
    eval_run_list,
    memory_analyze,
    memory_commit,
    memory_conflict_resolve,
    memory_conflicts,
    memory_context,
    memory_delete,
    memory_draft_confirm,
    memory_draft_get,
    memory_draft_list,
    memory_draft_reject,
    memory_history,
    memory_reprocess,
    memory_reprocess_status,
    memory_save,
    memory_search,
    memory_supersede,
    memory_update,
    memory_verify,
)
from central_brain.tools.modules import (  # noqa: F401
    module_compat_check,
    module_delete,
    module_file_delete,
    module_file_save,
    module_get,
    module_list,
    module_manifest_get,
    module_manifest_save,
    module_plan,
    module_save,
    module_search,
    module_update,
)
from central_brain.tools.notifications import (  # noqa: F401
    notifications_list,
    notifications_mark_read,
)
from central_brain.tools.people import (  # noqa: F401
    people_get,
    people_search,
)
from central_brain.tools.playbooks import (  # noqa: F401
    playbooks_get,
    playbooks_save,
    playbooks_search,
)
from central_brain.tools.runtime import (
    HOST,
    PORT,
    configure,
    get_db,
    mcp,
)
from central_brain.tools.runtime import (
    INSTRUCTIONS as INSTRUCTIONS,
)
from central_brain.web.ui import create_ui_routes


def create_app(db: Database | None = None) -> Starlette:
    """Build the combined Starlette app (UI + MCP)."""
    if db is not None:
        configure(db=db)

    database = get_db()

    from central_brain.runtime.backend import configure_runtime_store
    from central_brain.runtime.logging import configure_json_logging
    from central_brain.settings import load_settings

    configure_json_logging()
    configure_runtime_store(load_settings().redis_url)

    mcp._session_manager = None
    mcp.streamable_http_app()
    mcp_endpoint = StreamableHTTPASGIApp(mcp.session_manager)

    from central_brain.intelligence import auto_claims

    if auto_claims.enabled():
        auto_claims.install(database)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        from central_brain.intelligence.fast_path import start_embedding_prewarm

        start_embedding_prewarm(database)
        try:
            from central_brain.runtime import tasks as _tasks

            _tasks.mark_interrupted(database)
        except Exception:  # noqa: BLE001
            pass
        connector_loop = None
        try:
            from central_brain.capabilities.connectors import pipeline as connector_pipeline

            database.interrupt_stale_connector_runs()
            if (os.environ.get("CENTRALBRAIN_CONNECTOR_SCHEDULER") or "on").strip().lower() not in ("0", "false", "no", "off"):
                connector_loop = asyncio.create_task(connector_pipeline.schedule_loop(database))
        except Exception:  # noqa: BLE001 - connectors are optional (older schema)
            connector_loop = None
        try:
            from central_brain.runtime.metrics import set_gauge

            set_gauge("centralbrain_bot_tokens_expiring", float(database.bot_tokens_expiring()))
        except Exception:  # noqa: BLE001 - metrics are best effort (older schema)
            pass
        schedule = (
            asyncio.create_task(auto_claims.schedule_loop(database))
            if auto_claims.enabled()
            else None
        )
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            if connector_loop is not None:
                connector_loop.cancel()
            if schedule is not None:
                schedule.cancel()

    from central_brain import rbac

    rbac.set_audit_sink(getattr(database, "write_audit", None))
    from central_brain.bot_guard import make_guard

    rbac.set_bot_guard(make_guard(database))
    routes = (
        rbac.protect_routes(create_ui_routes(database))
        + rbac.protect_routes(contributed_routes(), strict=False)
    ) + [
        Route("/mcp", endpoint=mcp_endpoint),
        Route("/mcp/", endpoint=mcp_endpoint),
    ]

    app = Starlette(
        routes=routes,
        middleware=[
            Middleware(RuntimeMiddleware),
            Middleware(BearerAuthMiddleware, db=database),
        ],
        lifespan=lifespan,
    )
    return app


def main() -> None:
    from central_brain.settings import SettingsError, load_and_validate_boot_settings

    try:
        settings = load_and_validate_boot_settings()
    except SettingsError as exc:
        raise SystemExit(f"Invalid configuration: {exc}") from exc

    from central_brain.db.firstrun import FirstRunError, guard_before_migrate, record_install
    from central_brain.db.migrate import apply_migrations, wait_for_postgres

    url = settings.require_database_url()
    try:
        wait_for_postgres(url)
        first_run = guard_before_migrate(url)
        print(f"  first-run state: {first_run.state}")
    except FirstRunError as exc:
        raise SystemExit(f"First-run guard: {exc}") from exc

    try:
        result = apply_migrations(url)
        print(f"  schema: {result.revision} (stamped={result.stamped})")
    except Exception as exc:
        raise SystemExit(f"Schema migration failed: {exc}") from exc

    try:
        from central_brain.embeddings.service import warm_embedding_service

        warm_embedding_service()
    except Exception as exc:
        print(f"  embedding warmup skipped: {type(exc).__name__}")

    db = get_db()
    try:
        record_install(url, state_before=first_run.state, revision=result.revision)
    except Exception as exc:  # noqa: BLE001 - marker is best effort after a good start
        print(f"  install marker skipped: {type(exc).__name__}")
    from central_brain import rbac

    print(f"  rbac mode: {rbac.mode()}")
    try:
        from central_brain.runtime.eval_schedule import WeeklyEvalScheduler, status

        if WeeklyEvalScheduler(db).start():
            st = status(db)
            print(f"  eval schedule: {st['schedule']} {st['timezone']} (next {st['next_run']})")
        else:
            print("  eval schedule: off")
    except Exception as exc:  # noqa: BLE001 - eval must never block startup
        print(f"  eval schedule skipped: {type(exc).__name__}")
    print(f"CentralBrain listening on http://{HOST}:{PORT}")
    # Redact password in DSN for logs
    dsn_display = db.path
    if "@" in dsn_display and "://" in dsn_display:
        try:
            pre, rest = dsn_display.split("://", 1)
            creds, hostpart = rest.split("@", 1)
            if ":" in creds:
                user = creds.split(":", 1)[0]
                dsn_display = f"{pre}://{user}:***@{hostpart}"
        except ValueError:
            pass
    print(f"  database: {dsn_display}")
    if db.bootstrap_info:
        info = db.bootstrap_info
        print(f"  super_admin: {info['username']}")
        if info["token_source"] == "file":
            print(f"  admin token: {info['token_path']}")
        else:
            print("  admin token: from CENTRALBRAIN_ADMIN_TOKEN")
    else:
        print("  super_admin: already configured")
    print(f"  UI:       http://{HOST}:{PORT}/")
    print(f"  Users:    http://{HOST}:{PORT}/users")
    print(f"  MCP:      http://{HOST}:{PORT}/mcp")

    app = create_app()
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
