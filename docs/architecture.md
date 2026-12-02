# Architecture

This is the current **CentralBrain** product architecture document. 

The supported runtime is one Compose project named `centralbrain`: app (`central_brain`), Postgres 16 + pgvector, Redis (optional for the app; in-process fallback), pgAdmin, and a backup job. MCP is FastMCP over Streamable HTTP at `/mcp`. The login cookie is `centralbrain_token`. Liveness is `/health` and `/live`; readiness is `/ready` (Postgres + Alembic at head). Optional Cloudflare Tunnel is the `cloudflared` Compose service, which points at `http://app:8765`.

## Overview


```text
Cursor  ──MCP Streamable HTTP + Bearer──►  central_brain/server.py (FastMCP)
Browser ──HTML/forms + cookie/Bearer────►  central_brain/web/
                                              │
                    memory_extract / memory_ingest / memory_analyze
                                              ▼
                                    central_brain/intelligence/
                                    (LangGraph + rules/LLM extract + drafts)
                                              │
                                              ▼
                                         central_brain/db/
                                         central_brain/embeddings/ (local)
                                              │
                                              ▼
                         PostgreSQL + pgvector
                         tsvector FTS  +  vector cosine
                         → hybrid ranking
                         → memory_decisions / memory_drafts
```

Optional: Browser/Cursor ──HTTPS──► Cloudflare edge ──Tunnel──► cloudflared
                                                              ──► app:8765

## Hybrid retrieval

```text
PostgreSQL tsvector (keyword)   +   pgvector cosine (semantic, local embeddings)
        │  validity filter: valid_from <= now < valid_until  (or as_of)
        ↓
   Reciprocal Rank Fusion (intelligence/ranking.py, MEMORY_RANKER=rrf|legacy)
        × verification × evidence/authority × stability-aware freshness  →  `why`
        ↓
   conflicts.resolve_for_retrieval  (open contradicts → loser demoted + conflict_note)
        ↓
   MCP memory_search / memory_context / UI search
```

Privacy: embeddings are generated **locally** (fastembed/ONNX). No memory text is sent to cloud embedding APIs. Data stays in the configured PostgreSQL database.

## Process model

| Piece | Role |
|-------|------|
| `central_brain/server.py` | Entry point: FastMCP tools, mounts UI routes, uvicorn |
| `central_brain/web/` | Bootstrap 5 + SB Admin 2–style HTML CRUD + JSON API (memories, drafts, modules, users, projects); static assets under `web/static/` |
| `central_brain/auth.py` | Bearer/cookie → user lookup; contextvar for MCP |
| `central_brain/db/` | Schema, CRUD, FTS + pgvector search, ACL, context ranking |
| `central_brain/embeddings/` | Local embedding provider (fastembed); injectable for tests |
| `central_brain/intelligence/` | Phase 3–6: analyze/drafts, LangGraph extract/ingest/reason/learn, evaluation, adaptive retrieval; centralized `post_chat_completion` + fail-open LLM usage logging |
| `central_brain/search_log.py` | Fail-open memory search access logging (`memory_search_logs`) |
| `central_brain/search_engine/` | Search Engine RAG (Memories + Modules), UI/API routes, `search_engine_logs` |
| `central_brain/models.py` | Enums, dataclasses, validation, secret scan, token hashing |
| `python -m central_brain` | Process entry (Docker `CMD`) |
| `Dockerfile` / `docker-compose.yml` | App + `pgvector/pgvector:pg16`; optional `cloudflared` / `pgadmin` profiles |

## Design principles

- **Local-first** — bind `127.0.0.1`; embeddings on-device
- **Single database** — PostgreSQL is the source of truth (FTS + vectors)
- **Token auth** — no passwords; admin mints user tokens in the UI
- **Project isolation** — ACL applied in SQL for keyword and semantic paths
- **FTS-safe writes** — embedding failure does not drop the memory
- **Analyze ≠ commit** — proposals become drafts unless `auto_safe` SAVE criteria match (`MEMORY_AUTO_COMMIT=false`)
- **Phase 4 auto_safe (deploy)** — high-confidence SAVE commits live; UPDATE/SUPERSEDE stay drafts; `MEMORY_EXTRACT_MODE=off` writes nothing
- **Event enrich (deploy)** — `memory_context` / `memory_search` attach evaluations; search may attach `cognitive` (`MEMORY_AUTO_ENRICH` / `MEMORY_AUTO_REASON_ON_SEARCH`)
- **AI expansion** — query rewrite + context compress on context/search/reason; curator refines UPDATE/SUPERSEDE drafts; `memory_link_suggest` / `memory_ai_audit` / `module_plan`; module hybrid search; extract may return provisional links (suggestions only)
- **Observability (super_admin)** — fail-open `memory_search_logs` + `memory_llm_usage_logs`; dashboard `/admin/search-stats` with Chart.js summaries and DataTables SSP (top queries / recent searches / recent AI calls). No raw LLM prompts stored.
- **LangGraph = orchestration only** — does not replace Postgres, Phase 3, ACL, or MCP
- **Knowledge ≠ learning signals ≠ policy** — Phase 6 adapts retrieval via approved policies; never silently rewrites `developer_confirmed`
- **Secret rejection** — refuse content that looks like passwords/keys/tokens

## Phase 4 acquisition

`memory_extract` / `memory_ingest` run a LangGraph workflow (validate → ACL → debounce/dedupe → secret scan → hybrid extract → filter → Phase 3 analyze → `apply_auto_safe`). Deploy defaults: monitoring **on**, mode **auto_safe**. No conversation archive table.

## Event enrich

When `MEMORY_AUTO_ENRICH=true`, MCP/`/api/context` and MCP/`/api/search` attach compact `evaluations`. When `MEMORY_AUTO_REASON_ON_SEARCH=true` and `project` is set, search also runs `run_reason` (debounced; fail-open with `enrichment_error`).

## Observability logs

| Table | Written by | View |
|-------|------------|------|
| `memory_search_logs` | `search_and_log` (MCP / UI / API memory search) | `/admin/search-stats` + DataTables APIs |
| `memory_llm_usage_logs` | `post_chat_completion` (all chat completions) | Same dashboard (token cards + Recent AI calls) |

Both are fail-open. Super_admin only. See [web-ui.md](web-ui.md#admin-search-stats) and [data-model.md](data-model.md).

## 2.0 claims (Phase 1)

Memories are versioned, evidence-backed claims. No feature depends on git.

| Module | Role |
|--------|------|
| `db/database.py` | Claim columns, `memory_versions` row on every write, temporal supersede, `as_of`, `history`, `verify` |
| `intelligence/conflicts.py` | Rule classifier (temporal cue → supersede_candidate, scope marker → scope_split, negation/version → contradicts), optional LLM refine; opens `contradicts` links (source `system`) + SUPERSEDE drafts; fail-open hook after writes; human resolution |
| `intelligence/ranking.py` | Pure RRF + bounded multipliers + `why` payload |
| `intelligence/untrusted.py` | `<memory id=…>` delimiting + "data, not instructions" rule for every prompt and `context_text` |
| `intelligence/eval_lab.py` | Golden questions, retrieval / lifecycle metrics, runs, CI thresholds |
| `intelligence/reprocess.py` | Background upgrade jobs for existing data (backfill → embeddings → llm_enrich → conflicts → quality); cursor-resumable, cancellable, dry-run; in-process daemon thread with DB heartbeat |
| `web/ui_claims.py` | Claim / evidence / verify, conflicts and history panels; search "Why this memory?"; `/eval` |

Invariants: nothing is auto-superseded; `developer_confirmed` values are never overwritten by reprocess / LLM; injection-looking text from non-developer sources is rejected (save) or routed to REVIEW (analyze / ingest).

## Phase 6 learning

Experience events + on-demand aggregation (`memory_learning_status(evaluate=true)` / UI Evaluate). Pending proposals require human approve before project ranking/context policies activate. No model fine-tuning; no background daemon. Auto-enrich never auto-approves learning proposals.

## Request path (MCP)

1. Client sends `Authorization: Bearer <token>` to `/mcp`
2. `BearerAuthMiddleware` hashes the token (SHA-256) and loads an active user
3. User is stored on a contextvar
4. `memory_*` tools call `database.py` with that user for authorization

## Request path (UI)

1. Cookie or Bearer → same user resolution
2. HTML forms / JSON API under `/api/*`
3. Search supports `mode=keyword|semantic|hybrid` (default hybrid)
