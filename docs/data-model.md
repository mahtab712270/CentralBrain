# Data model

PostgreSQL database (env: `CENTRALBRAIN_DATABASE_URL`). Docker Compose uses service `postgres` and database `centralbrain`.

## Tables

### `memories`

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| project | TEXT | Project name |
| category | TEXT | Restricted enum |
| content | TEXT | Secret-scanned |
| importance | INTEGER | 1–5 |
| confidence | DOUBLE PRECISION | From source |
| source | TEXT | Restricted enum |
| status | TEXT | active / superseded / archived |
| created_at | TEXT | UTC ISO-8601 |
| updated_at | TEXT | UTC ISO-8601 |
| superseded_by | BIGINT FK | nullable |
| search_vector | tsvector | Maintained by trigger (keyword FTS) |
| embedding | vector(N) | pgvector; N = `MEMORY_EMBEDDING_DIMENSION` (default 384) |
| embedding_model | TEXT | Model id that produced the vector |
| embedding_version | TEXT | Config version string |
| embedding_content_hash | TEXT | SHA-256 of normalized content |
| embedding_status | TEXT | `pending` / `ready` / `failed` |
| scope | TEXT | 2.0 claim scope, e.g. `legacy MVC app`; `''` = project-wide (max 200) |
| evidence | JSONB | 2.0 list of `{kind, ref, excerpt, added_at}` (max 20); kinds below |
| valid_from | TEXT | 2.0 claim start (backfilled from `created_at`) |
| valid_until | TEXT | 2.0 claim end; set on supersede; NULL = open |
| verification_status | TEXT | `unverified` / `verified` / `disputed` (independent of `status`) |
| last_verified_at | TEXT | Last `memory_verify` (drives freshness) |
| stability | TEXT | `stable` (730-day half-life) / `moderate` (180) / `volatile` (30) |
| author_user_id | BIGINT | nullable |
| claims_checked_hash | TEXT | nullable; content hash last checked by `llm_enrich` (auto-run gate; excluded from version snapshots) |

Indexes: `(project, status, importance)`; GIN on `search_vector`. Exact cosine via `embedding <=> query` (no IVFFlat/HNSW in Phase 2).

Search: `keyword` uses `plainto_tsquery` + `ts_rank`; `semantic` uses pgvector; `hybrid` fuses both with Reciprocal Rank Fusion (`MEMORY_RANKER=rrf`, default) or the legacy weighted blend (`MEMORY_RANKER=legacy`). Search and context only return claims valid **now** (`valid_from <= now < valid_until`); `as_of` returns claims valid at that instant, superseded included.

**Evidence kinds → authority:** `repo_config` / `approved_doc` / `human_decision` 40 · `code_change` 25 · `conversation` / `generated_analysis` 20 · `llm_inference` 10.

### `memory_versions` (2.0)

Snapshot of the memory row (minus `embedding` / `search_vector`) written in the same transaction as every write.

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| memory_id | BIGINT | |
| version | INTEGER | 1, 2, … per memory |
| snapshot | JSONB | Full row after the change |
| change_kind | TEXT | `create` / `update` / `status` / `supersede` / `superseded` / `verify` / `conflict_resolve` / `reprocess_backfill` / `reprocess_enrich` |
| reason | TEXT | Optional human / system reason (≤1000) |
| actor_user_id | BIGINT | nullable (system / reprocess) |
| created_at | TEXT | |

### `memory_links` conflict lifecycle (2.0)

Added columns: `status` (`active` / `resolved` / `dismissed`), `resolution` (`supersede` / `scope_split` / `dismiss`), `resolved_at`, `resolved_by`, `note` (JSON for conflict links: `kind`, `newer_id`, `older_id`, `reason`, `detector`, `similarity`). The conflict engine creates `contradicts` links with `source=system`; link types also include `implements`, `applies_to`, `verified_by`.

### Eval lab (2.0)

| Table | Role |
|-------|------|
| `eval_questions` | Golden questions: `project`, `question`, `expected_memory_ids` JSONB, `expect_unknown`, `tags`, `created_by` |
| `eval_runs` | One row per run: `config` (ranker / mode / k) + aggregate `metrics` JSONB |
| `eval_run_results` | Per-question returned ids, recall / precision / reciprocal rank, latency |

### `memory_reprocess_jobs` (2.0)

Background upgrade jobs (super_admin). `project` (`*` = all), `steps` JSONB, `dry_run`, `pending_only` (scheduled auto jobs: `llm_enrich` skips rows already checked for their current content), `status` (`queued` / `running` / `done` / `failed` / `cancelled`), counters `total` / `processed` / `changed` / `skipped` / `failed`, `cursor` JSONB (`step`, `last_id`, `done_steps` — resume point), `summary` JSONB (per-step counters + error samples), `error`, `cancel_requested`, `started_by`, `created_at` / `started_at` / `heartbeat_at` / `finished_at`. Partial unique index on `project WHERE status IN ('queued','running')`; a `*` job additionally blocks per-project jobs in code.

### `memory_decisions`

Minimal audit of analyze/commit outcomes (Phase 3).

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| project | TEXT | |
| candidate_content | TEXT | |
| candidate_source | TEXT | nullable |
| action | TEXT | SAVE / UPDATE / SUPERSEDE / IGNORE / REVIEW |
| reason | TEXT | Human-readable explanation |
| confidence | DOUBLE PRECISION | nullable |
| existing_memory_id | BIGINT | nullable |
| resulting_memory_id | BIGINT | nullable |
| user_id | BIGINT | nullable |
| created_at | TEXT | UTC ISO-8601 |

### `users`

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| username | TEXT UNIQUE | |
| token_hash | TEXT UNIQUE | SHA-256 of bearer token |
| role | TEXT | super_admin / user |
| status | TEXT | active / disabled |
| display_name | TEXT | profile |
| email | TEXT | profile |
| notes | TEXT | profile |
| created_at / updated_at | TEXT | |

### `user_projects`

| Column | Type |
|--------|------|
| user_id | FK users |
| project | TEXT (project name) |
| created_at | TEXT |
| PK | (user_id, project) |

### `projects`

| Column | Type |
|--------|------|
| id | BIGINT IDENTITY PK |
| name | TEXT UNIQUE |
| description | TEXT |
| notes | TEXT |
| created_at / updated_at | TEXT |

On startup, distinct names from `memories`, `modules`, and `user_projects` are inserted into `projects` if missing (`ensure` / migrate).

### `modules`

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| project | TEXT | Project name (assignment-scoped) |
| slug | TEXT | Unique per project (e.g. `jwt-auth`) |
| title | TEXT | Display name |
| description | TEXT | Short summary |
| category | TEXT | Module category enum |
| stack | TEXT | Language/stack enum |
| version | TEXT | Free text (e.g. `1.0.0`) |
| incorporate_notes | TEXT | How to wire into another project |
| status | TEXT | active / archived |
| search_text | TEXT | Denormalized file bodies for FTS |
| search_vector | tsvector | Maintained by trigger |
| created_at / updated_at | TEXT | UTC ISO-8601 |

Unique: `(project, slug)`. Indexes: `(project, status)`; GIN on `search_vector`.

### `module_files`

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| module_id | BIGINT FK | `ON DELETE CASCADE` → modules |
| path | TEXT | Relative POSIX path |
| kind | TEXT | code / ui / docs / config / test |
| content | TEXT | Secret-scanned; max 50 MB |
| created_at / updated_at | TEXT | |

Unique: `(module_id, path)`. Max 100 files per module.

### Phase 6 learning tables

| Table | Role |
|-------|------|
| `memory_experience_events` | Compact project-scoped signals (no conversation archive) |
| `memory_learning_profiles` | Derived per-memory rates / `evidence_score` / 2.0 `quality` (reprocess `quality` step; does not overwrite `memories.confidence`) |
| `memory_learning_proposals` | Explainable pending/approved/rejected/applied adaptations |
| `memory_learning_policies` | Active approved policies (e.g. project hybrid weights) |

### `memory_search_logs`

Access log for memory searches (MCP `memory_search`, UI `/search`, API `/api/search`). Module search is not logged. Super-admin analytics only.

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| project | TEXT | May be empty for cross-project search |
| query | TEXT | Truncated (~500); secret-looking → `[redacted]` |
| mode | TEXT | keyword / semantic / hybrid |
| category | TEXT | Optional filter |
| hit_count | INTEGER | Result count |
| result_ids | JSONB | Top memory ids (cap 20), not content |
| latency_ms | INTEGER | |
| user_id | BIGINT | nullable |
| source | TEXT | `mcp` / `ui` / `api` |
| error | TEXT | nullable short error if search failed |
| created_at | TEXT | UTC ISO-8601 |

Indexes: `(created_at DESC)`, `(project, created_at DESC)`, `(user_id, created_at DESC)`.

### `search_engine_logs`

Q&A log for Search Engine RAG (MCP `search_engine`, UI `/search-engine`, API `/api/search-engine`). Schema owned by `central_brain/search_engine/` (created on first use). Secret-looking question/answer → `[redacted]`.

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| request_id | TEXT | Pipeline UUID |
| project | TEXT | Required project scope |
| question | TEXT | Truncated; secret-looking → `[redacted]` |
| answer | TEXT | Truncated; secret-looking → `[redacted]` |
| grounded | BOOLEAN | |
| confidence | DOUBLE PRECISION | |
| stop_reason | TEXT | e.g. `complete` / `no_evidence` |
| supporting_memory_ids | JSONB | Cited memory ids |
| supporting_module_ids | JSONB | Cited module ids |
| related_memory_ids | JSONB | Retrieved memory ids |
| related_module_ids | JSONB | Retrieved module ids |
| user_id | BIGINT | nullable |
| source | TEXT | `mcp` / `ui` / `api` |
| latency_ms | INTEGER | |
| error | TEXT | nullable short error |
| created_at | TEXT | UTC ISO-8601 |

Indexes: `(created_at DESC)`, `(project, created_at DESC)`, `(user_id, created_at DESC)`.

### `memory_llm_usage_logs`

Fail-open token usage rows for OpenAI-compatible chat completions (`post_chat_completion`). No raw prompts/completions stored. Super-admin analytics on `/admin/search-stats`.

| Column | Type | Notes |
|--------|------|-------|
| id | BIGINT IDENTITY PK | |
| purpose | TEXT | `judge` / `extract` / `reason` / `search_engine` / `rewrite` / `compress` / `curate` / `audit` / `link_suggest` / `module_plan` / `conflict` / `reprocess` / `other` |
| model | TEXT | Model id used |
| project | TEXT | Optional project scope |
| user_id | BIGINT | nullable |
| prompt_tokens | INTEGER | |
| completion_tokens | INTEGER | |
| total_tokens | INTEGER | |
| estimated | BOOLEAN | True when provider omitted usage (~chars/4) |
| latency_ms | INTEGER | |
| ok | BOOLEAN | False on failed HTTP path when logged |
| error | TEXT | nullable short error |
| created_at | TEXT | UTC ISO-8601 |

Indexes: `(created_at DESC)`, `(purpose, created_at DESC)`, `(project, created_at DESC)`.

## Enums

See [mcp-tools.md](mcp-tools.md) for memory category / source / status lists.

**Module categories:** `auth`, `ui`, `api`, `database`, `crud`, `integration`, `workflow`, `other`

**Module stacks:** `csharp`, `python`, `typescript`, `sql`, `mixed`, `other`

**Module statuses:** `active`, `archived`

**File kinds:** `code`, `ui`, `docs`, `config`, `test`

## Migrations

Idempotent on startup:

- `CREATE EXTENSION IF NOT EXISTS vector`
- Create tables / triggers / GIN indexes if missing
- `ALTER TABLE memories ADD COLUMN IF NOT EXISTS` embedding metadata + `embedding vector(N)` (N = `MEMORY_EMBEDDING_DIMENSION`)
- Fail startup if existing `embedding` vector size ≠ configured dimension
- Backfill project names into `projects` (from memories, modules, assignments)
- 2.0 claim columns + `memory_links` lifecycle columns; cheap rule backfill (`valid_from = created_at`, superseded `valid_until = updated_at`, `developer_confirmed` → `verified`)

One-shot SQLite → Postgres (legacy): `scripts/migrate_sqlite_to_postgres.py`.  
Embedding backfill / model change: `scripts/reindex_embeddings.py`.  
Full 2.0 upgrade of existing rows (stability defaults, authors, embeddings, conflicts, quality, optional LLM enrich): **Projects → Reprocess** or `scripts/reprocess.py` (see [operations.md](operations.md#reprocess-existing-data-20)).

## Integrity notes

- Soft supersede keeps history; search/context skip `superseded` / `archived` and expired claims
- Every write is versioned in `memory_versions`; nothing is auto-superseded — conflicts become open links + drafts
- Project access is enforced in SQL for keyword and semantic memory search
- Secret-looking content is rejected before insert/update
- Embedding failure does not delete the memory (`embedding_status=failed`; FTS still works)
- API/UI never return raw embedding vectors
