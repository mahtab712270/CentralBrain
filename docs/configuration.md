# Configuration

`CENTRALBRAIN_*` is the environment prefix. The table below lists the supported names.

## Environment variables

| Variable | Default (native) | Purpose |
|----------|------------------|---------|
| `CENTRALBRAIN_HOST` | `127.0.0.1` | Bind address |
| `CENTRALBRAIN_PORT` | `8765` | Bind port |
| `CENTRALBRAIN_DATABASE_URL` | `postgresql://USER:PASSWORD@127.0.0.1:5432/DBNAME` (Compose builds it from `POSTGRES_*`) | PostgreSQL DSN |
| `CENTRALBRAIN_ADMIN_USER` | `admin` | First super_admin username |
| `CENTRALBRAIN_ADMIN_TOKEN` | (none) | First admin token; skips writing token file if set |
| `CENTRALBRAIN_ADMIN_TOKEN_PATH` | `~/.centralbrain/admin.token` | Admin token file path |
| `CENTRALBRAIN_COOKIE_SECURE` | (unset / false) | Set `1` / `true` / `yes` so the login cookie gets the `Secure` flag (required for HTTPS via Cloudflare Tunnel) |
| `CLOUDFLARE_TUNNEL_TOKEN` | (none) | Tunnel token for the optional `cloudflared` Compose service (profile `cloudflare`) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | (Compose) | Postgres container bootstrap |
| `PGADMIN_DEFAULT_EMAIL` | `admin@local.dev` | pgAdmin login email (Compose profile `pgadmin`) |
| `PGADMIN_DEFAULT_PASSWORD` | (required if profile on) | pgAdmin login password |
| `MEMORY_EMBEDDING_PROVIDER` | `ollama` | `ollama` (OpenAI `/v1/embeddings`) or `fastembed` (local ONNX) |
| `MEMORY_EMBEDDING_MODEL` | `nomic-embed-text` | Embedding model id (Ollama or fastembed) |
| `MEMORY_EMBEDDING_DIMENSION` | `768` | Must match `memories.embedding` vector size (nomic = 768) |
| `MEMORY_EMBEDDING_VERSION` | `2` | Bump when forcing model-family reindex |
| `MEMORY_KEYWORD_WEIGHT` | `0.35` | Hybrid ranking weight |
| `MEMORY_SEMANTIC_WEIGHT` | `0.40` | Hybrid ranking weight |
| `MEMORY_IMPORTANCE_WEIGHT` | `0.10` | Hybrid ranking weight |
| `MEMORY_CONFIDENCE_WEIGHT` | `0.05` | Hybrid ranking weight |
| `MEMORY_RECENCY_WEIGHT` | `0.10` | Hybrid ranking weight |
| `MEMORY_AUTO_COMMIT` | `false` | Full unrestricted auto-commit stays off |
| `MEMORY_MIN_CONFIDENCE` | `0.50` | Analyze → REVIEW below this; also auto_safe SAVE gate |
| `MEMORY_DUPLICATE_THRESHOLD` | `0.95` | Cosine similarity → duplicate IGNORE |
| `MEMORY_SIMILAR_THRESHOLD` | `0.88` | Cosine similarity → similar UPDATE/IGNORE |
| `MEMORY_CONFLICT_THRESHOLD` | `0.85` | Cosine + conflict cues → SUPERSEDE/REVIEW |
| `MEMORY_LLM_JUDGE` | `false` (unset) / deploy often `true` | Call OpenAI-compatible LLM to decide actions |
| `MEMORY_LLM_BASE_URL` | native: `http://127.0.0.1:11434/v1`; Compose default: `http://host.docker.internal:11434/v1` | Chat + embeddings base (Ollama OpenAI-compatible `/v1`) |
| `MEMORY_LLM_API_KEY` | (empty) | Bearer token — required non-empty to enable LLM calls; Ollama accepts any value (e.g. `ollama`) |
| `MEMORY_LLM_MODEL` | `qwen3:14b` | Fallback Ollama model when a role-specific var is unset |
| `MEMORY_LLM_REASON_MODEL` | `qwen3:30b` | Grounded reasoning (`memory_reason`) |
| `MEMORY_LLM_EXTRACT_MODEL` | `qwen3:14b` | Conversation → candidate extraction |
| `MEMORY_LLM_JUDGE_MODEL` | `qwen3:8b` | Fast action judge (SAVE/UPDATE/SUPERSEDE/IGNORE/REVIEW) |
| `MEMORY_LLM_TIMEOUT_SEC` | `60` | HTTP timeout for judge / extract |
| `MEMORY_LLM_REASON_TIMEOUT_SEC` | `180` | HTTP timeout for reasoner (larger model) |
| `MEMORY_PROPOSE_ON_SAVE` | `false` (deploy: `true`) | If true, `memory_save` analyzes then `apply_auto_safe` |
| `MEMORY_CONVERSATION_MONITOR` | `false` (deploy: `true`) | Phase 4: UI monitoring flag |
| `MEMORY_EXTRACT_MODE` | `draft_only` (deploy: `auto_safe`) | `draft_only` \| `auto_safe` \| `off` |
| `MEMORY_EXTRACT_MIN_IMPORTANCE` | `3` | Drop candidates below this importance |
| `MEMORY_EXTRACT_MAX_CANDIDATES` | `5` | Cap candidates per extract/ingest |
| `MEMORY_EXTRACT_DEBOUNCE_SEC` | `30` | Session debounce + auto-reason debounce |
| `MEMORY_EXTRACT_USE_LLM` | key-dependent | Hybrid extract uses LLM when key set |
| `MEMORY_AI_QUERY_REWRITE` | key-dependent | LLM expands search/reason queries (fail-open) |
| `MEMORY_AI_CONTEXT_COMPRESS` | key-dependent | LLM compresses `context_text` with cited memory ids |
| `MEMORY_AI_CONTEXT_TOKEN_BUDGET` | `2000` | Approx token budget for `memory_context` (rule-based pruning and LLM compressor); clamped 200–8000 |
| `MEMORY_CONTEXT_MAX_CHARS_PER_ITEM` | `300` | Per-memory char cap in compact `memory_context` responses; clamped 80–4000 |
| `MEMORY_AI_CURATE` | key-dependent | LLM refines UPDATE/SUPERSEDE draft text |
| `MEMORY_AUTO_ENRICH` | `false` (deploy: `true`) | Attach evaluations on context/search |
| `MEMORY_AUTO_REASON_ON_SEARCH` | `false` (deploy: `true`) | Attach `cognitive` via `run_reason` when project set |
| `CENTRALBRAIN_TEAMS` | `off` | Phase 11.1: apply team grants (effective role = max of direct membership and team grants; bots capped at Editor). Off = teams can be prepared but give no access |
| `CENTRALBRAIN_ALLOW_SCHEMA_AHEAD` | `false` | Let this app start (and `/health/ready` pass) on a database migrated by a newer app; for app-only rollbacks |
| `CENTRALBRAIN_BOT_DRAFT_POLICY` | `on` | Bot (service) writes to client and shared spaces become drafts; only people confirm them. Private and team spaces stay direct |
| `CENTRALBRAIN_SOURCES_DIR` | `./docker/sources-empty` | Host folder mounted read-only at `/sources` for folder connectors (compose) |
| `CENTRALBRAIN_CONNECTOR_ROOTS` | `/sources` | Folders a connector may read (`;`-separated) |
| `CENTRALBRAIN_CONNECTOR_MAX_JOBS` | `2` | Connector runs at the same time |
| `CENTRALBRAIN_CONNECTOR_LLM` | `off` | Use the LLM extractor on connector text instead of plain chunks |
| `CENTRALBRAIN_CONNECTOR_SCHEDULER` | `on` | Start `every:N` connectors automatically (only active ones) |
| `CENTRALBRAIN_SECRETS_DIR` | `/data/secrets` | Where connector secret files live (not in DB dumps) |
| `CENTRALBRAIN_RETENTION_AUTO` | `off` | Apply each space's retention policy every 6 h (never deletes memories) |
| `CENTRALBRAIN_EXPORTS_DIR` | `/data/exports` | Where pre-delete space exports are written |
| `CENTRALBRAIN_BOT_FAST_SEARCH` | `true` | Bots (`service` role) skip query rewrite, evaluations, cognitive reason and LLM context compression on search/context; payload gains `fast_path: true`. ACL and retrieval unchanged |
| `CENTRALBRAIN_EMBED_PREWARM` | `true` | Load the embedding model in a background thread at app startup so the first search is not cold (~8 s) |
| `MEMORY_EMBED_CACHE_SIZE` | `2048` | In-process LRU of embedding vectors keyed by exact text (queries and evaluated memories); `0` disables |
| `MEMORY_FRESHNESS_HALF_LIFE_DAYS` | (unset) | Global freshness half-life override; unset = per-memory stability half-life (volatile 30 / moderate 180 / stable 730 days) |
| `MEMORY_RANKER` | `r2` | Hybrid ranker: `r2` (3.5.0: RRF + local rerank + MMR + graph/code expansion) \| `rrf` (Reciprocal Rank Fusion + bounded multipliers) \| `legacy` (weighted blend) |
| `CENTRALBRAIN_LEARNING_REPLAY` | `require` | 3.9.0: learning proposals need a passing eval replay before approval; `off` removes the check |
| `CENTRALBRAIN_TASK_WORKERS` | `2` | 3.8.0: background threads for long jobs started with `task_start` |
| `CENTRALBRAIN_FIREWALL` | `enforce` | 3.7.0 Memory Firewall: `enforce` applies admit / draft / reject; `report` only reports |
| `CENTRALBRAIN_FIREWALL_MIN_QUALITY` | `0.35` | Quality score below this sends a candidate to review |
| `CENTRALBRAIN_FIREWALL_RELATED_SIM` | `0.80` | Similarity for "related" memories (contradiction check) |
| `CENTRALBRAIN_GROUNDED` | `on` | 3.6.0: add `answer_structure` (Known / Evidence / Unknown with citations) to answers; `off` removes it |
| `MEMORY_R2_RERANK` | `on` | `off` skips the cross-encoder (r2 keeps MMR and expansion) |
| `MEMORY_R2_RERANK_MODEL` | `Xenova/ms-marco-MiniLM-L-6-v2` | fastembed cross-encoder (local) |
| `MEMORY_R2_CE_WEIGHT` | `0.7` | Weight of the rerank order vs the RRF order (0..1) |
| `MEMORY_R2_FUSE_K` | `10` | Reciprocal-rank constant for the fusion |
| `MEMORY_R2_POOL` | `30` | Candidates reranked |
| `MEMORY_R2_MMR_LAMBDA` / `MEMORY_R2_MMR_DUP_SIM` | `0.85` / `0.92` | MMR (1.0 disables); only near-duplicates above the similarity are pushed down |
| `MEMORY_R2_EXPAND` / `MEMORY_R2_EXPAND_AFTER` / `MEMORY_R2_EXPAND_FROM` | `2` / `8` / `3` | Linked memories added, from which position, seeded by the top N |
| `MEMORY_RRF_K` | `60` | RRF constant `k` |
| `MEMORY_SEMANTIC_MIN_SIMILARITY` | (unset) | Optional semantic floor for RRF candidates (off by default) |
| `MEMORY_CONFLICT_DETECT` | `true` | 2.0 conflict engine after save / confirm / auto-safe (fail-open) |
| `MEMORY_CONFLICT_DETECT_THRESHOLD` | `0.72` | Min cosine for conflict neighbours |
| `MEMORY_CONFLICT_LLM` | `false` | LLM second opinion on rule-detected conflicts (purpose `conflict`) |
| `MEMORY_EVAL_UNKNOWN_SIM` | `0.5` | Unused since 2.2.0 (eval lab uses the search abstention below) |
| `CENTRALBRAIN_ABSTAIN` | `on` | 2.2.0: "no confident match / I don't know" instead of weak hits (`off` = 2.1 behaviour) |
| `CENTRALBRAIN_ABSTAIN_MIN_SIM` | `0.55` | Abstain when the best semantic similarity is below this (no keyword match) |
| `CENTRALBRAIN_ABSTAIN_STRICT_SIM` | `0.72` | Abstain when a name-like query term (iOS, MongoDB, Kafka) is in no memory and similarity is below this |
| `CENTRALBRAIN_ABSTAIN_MAX_UNKNOWN_TERMS` | `2` | Abstain when this many query terms occur in no visible memory |
| `CENTRALBRAIN_ABSTAIN_SHOW_LOW` | `on` | Return weak hits as flagged `low_confidence_hits` (never as answers) |
| `CENTRALBRAIN_ABSTAIN_LOW_LIMIT` | `3` | How many low-confidence hits to return |
| `CENTRALBRAIN_EVAL_SCHEDULE` | `mon 03:00` | Weekly golden-question eval inside the app (`<weekday> HH:MM` or `off`) |
| `CENTRALBRAIN_EVAL_TZ` | `Asia/Dhaka` (Compose and `.env.example` set `UTC`) | Time zone for the schedule (IANA name or `+06:00`) |
| `CENTRALBRAIN_EVAL_PROJECTS` | (all with questions) | Comma list of projects for the weekly eval |
| `CENTRALBRAIN_EVAL_BASELINE` | (empty, no alert); e.g. `recall@5=0.70,mrr=0.60,idk_accuracy=0.90` | Weekly regression alert thresholds |
| `CENTRALBRAIN_EVAL_CATCHUP_HOURS` | `24` | Run a missed slot if the app comes back within this window |
| `MEMORY_REPROCESS_MIN_CONFIDENCE` | `0.7` | Reprocess `llm_enrich`: skip LLM suggestions below this |
| `MEMORY_REPROCESS_STALE_SEC` | `600` | Reprocess job with an older heartbeat and no live thread is marked interrupted (resumable) |
| `MEMORY_AUTO_CLAIMS` | `true` | Auto-run claim enrichment master switch (write listener, on-view queue, schedule); the per-memory **Auto-fill** button always works |
| `MEMORY_AUTO_CLAIMS_STEPS` | `llm_enrich,embeddings,conflicts,quality` | Steps run automatically (any reprocess step; run in fixed order) |
| `MEMORY_AUTO_CLAIMS_ON_SAVE` | `true` | Queue a memory after create / update / supersede (reprocess and status-only writes are ignored) |
| `MEMORY_AUTO_CLAIMS_ON_VIEW` | `true` | Opening a memory whose current content has not been checked queues it (needs an LLM; 10 min cooldown per memory) |
| `MEMORY_AUTO_CLAIMS_INTERVAL_HOURS` | `24` | Periodic all-projects `pending_only` reprocess job; `0` disables. First run ~5 min after start; skipped while another job is active |
| `MEMORY_AUTO_CLAIMS_DELAY_SEC` | `5` | Debounce before a queued memory runs, so quick successive edits share one run |
| `MEMORY_RELATION_DEPTH` | `1` | Relationship expansion depth |
| `MEMORY_RELATION_EXPAND_LIMIT` | `8` | Max related memories per seed |
| `MEMORY_LEARNING_ENABLED` | `true` | Phase 6 adaptive learning master switch |
| `MEMORY_LEARNING_MIN_EVENTS` | `30` | Min labeled events before ranking proposal |
| `MEMORY_LEARNING_SCOPE` | `project` | `project` \| `project_and_global` (global = meta-ranking only) |
| `MEMORY_LEARNING_MAX_WEIGHT_DELTA` | `0.15` | Max per-signal weight shift vs env baseline |
| `CENTRALBRAIN_TEST_DATABASE_URL` | (tests) | Disposable Postgres DB for pytest |

### Docker image / Compose defaults

The [Dockerfile](../Dockerfile) sets:

| Variable | Image value |
|----------|-------------|
| `CENTRALBRAIN_HOST` | `0.0.0.0` (required so published ports work) |
| `CENTRALBRAIN_PORT` | `8765` |
| `CENTRALBRAIN_ADMIN_TOKEN_PATH` | `/data/admin.token` |

Compose sets `CENTRALBRAIN_DATABASE_URL` to the `postgres` service (see [`.env.example`](../.env.example)). Image: **`pgvector/pgvector:pg16`**.

### Role-based Ollama models

Chat and embeddings share `MEMORY_LLM_BASE_URL` (Ollama OpenAI-compatible API). Defaults:

| Role | Env | Default |
|------|-----|---------|
| Reasoning | `MEMORY_LLM_REASON_MODEL` | `qwen3:30b` |
| Memory formation (extract) | `MEMORY_LLM_EXTRACT_MODEL` | `qwen3:14b` |
| Fast judge | `MEMORY_LLM_JUDGE_MODEL` | `qwen3:8b` |
| Embeddings | `MEMORY_EMBEDDING_MODEL` | `nomic-embed-text` (dim **768**, provider `ollama`) |
| Coding agent | (Cursor only) | `qwen3-coder:30b` — not called by the memory server |

JSON chat calls send `think: false` so Qwen3 thinking traces do not break parsing. Changing embedding dimension auto-migrates `memories.embedding` and clears vectors; run `python scripts/reindex_embeddings.py --force` afterward.

Every chat completion goes through `post_chat_completion`, which fail-open logs token usage to `memory_llm_usage_logs` (no env toggle; no raw prompts). View totals on `/admin/search-stats` (super_admin).

[docker-compose.yml](../docker-compose.yml) runs the stack (app, Postgres + pgvector, Redis, pgAdmin, backup). It bind-mounts `./data` → `/data` (admin token, secrets, exports), uses Docker volumes for Postgres data, and publishes only **`127.0.0.1:8765`** (app) and **`127.0.0.1:5050`** (pgAdmin). Postgres is not published unless you add the `docker-compose.host-pg-port.yml` overlay (`127.0.0.1:5433`). Do not change the host bind to `0.0.0.0` unless you intentionally expose the service on your network and accept the extra risk.

Optional Compose profile **`cloudflare`** (alias `tunnel`) runs `cloudflare/cloudflared` with `TUNNEL_TOKEN` from `.env`. Publish your hostname (for example `memory.example.com`) with **Service URL** `http://app:8765`. See [Getting started: Cloudflare Tunnel](getting-started.md#cloudflare-tunnel-memoryexamplecom).

Put env vars in `.env` next to `docker-compose.yml` (template: [`.env.example`](../.env.example)). Do not keep Postgres data on a cloud-synced folder; use Docker volumes.

## Files created at runtime

| Path | Purpose |
|------|---------|
| `~/.centralbrain/admin.token` | Bootstrap super_admin plaintext token — native run |
| `.\data\admin.token` | Admin token on host (Docker deploy) |
| `/data/admin.token` | Same token inside the container |
| Docker volume `centralbrain_centralbrain-pgdata` | PostgreSQL data files |

## Dependencies

From `requirements.txt`:

- `mcp>=1.9.0,<2` — official MCP SDK (FastMCP / Streamable HTTP)
- `uvicorn` — ASGI server
- `psycopg[binary]>=3.2` — PostgreSQL driver
- `pgvector` — vector type for psycopg
- `fastembed` — local ONNX embeddings (no cloud API)
- `httpx` — tests / clients
- `pytest`, `pytest-asyncio` — test suite

## Cursor MCP snippet

**Local:**

```json
{
  "mcpServers": {
    "centralbrain": {
      "url": "http://127.0.0.1:8765/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TOKEN"
      }
    }
  }
}
```

**Cloudflare Tunnel (`memory.example.com`):**

```json
{
  "mcpServers": {
    "centralbrain": {
      "url": "https://memory.example.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TOKEN"
      }
    }
  }
}
```

Typical Windows path: `%USERPROFILE%\.cursor\mcp.json`.

## Recommended PowerShell start (native)

Needs a running Postgres and `CENTRALBRAIN_DATABASE_URL`:

```powershell
.\.venv\Scripts\Activate.ps1
$env:CENTRALBRAIN_DATABASE_URL = "postgresql://USER:PASSWORD@127.0.0.1:5433/DBNAME"
Remove-Item Env:CENTRALBRAIN_TOKEN,Env:CENTRALBRAIN_ADMIN_TOKEN -ErrorAction SilentlyContinue
python -m central_brain
```

Only one process should listen on port **8765**.
