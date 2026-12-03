# MCP tools

Transport: **Streamable HTTP** at `http://127.0.0.1:8765/mcp`  
Auth: `Authorization: Bearer <token>`  
SDK: Official MCP Python SDK v1 FastMCP (`mcp>=1.9,<2`)

All tools return JSON text. Errors: `{"error":"..."}`.

Project access is enforced for every tool using the authenticated user.

## Tools

### `memory_context`

Return compact **active** project context for Cursor (max 12 memories) plus `context_text`.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `focus_query` | string | `""` — hybrid-search hits for this text are ranked first |
| `detail` | string | `compact` (`compact` \| `full`) |

Prioritizes developer-confirmed + source authority, durable categories, importance/confidence, and recency (~30-day half-life). Soft-demotes low importance (`≤2`) unless developer_confirmed. With `focus_query`, matching memories move to the top; the rest keep that order.

**Pruning (`detail="compact"`, default):** memories are added in rank order until the approximate budget (`MEMORY_AI_CONTEXT_TOKEN_BUDGET` × 4 chars) is used; each item is trimmed to `MEMORY_CONTEXT_MAX_CHARS_PER_ITEM` chars. `memories` rows are slim (`id`, `category`, `importance`, `source`, `content`). Works without an LLM; when `MEMORY_AI_CONTEXT_COMPRESS` is on, the LLM compressor runs on the kept set only.

**`detail="full"`:** previous behavior — all selected rows with every field, untrimmed.

Response: `memories`, `context_text`, and `context_pack` (`detail`, `pruned`, `omitted_ids`, `approx_tokens`, `token_budget`, plus `llm_compressed` / `cited_ids` / `llm_model` when compressed). Fetch an omitted memory with `memory_search` or `detail="full"`. When `MEMORY_AUTO_ENRICH=true`, also `evaluations` (and optional `enrichment_error`).

`memory_context` is **read-only**: it never modifies stored memories (content, status, importance, links, embeddings, usage counters). Trimming applies to the response only.

### `memory_search`

Hybrid retrieval over **active** memories (Postgres FTS + pgvector). Default mode is `hybrid`.

| Arg | Type | Default |
|-----|------|---------|
| `query` | string | required |
| `project` | string | `""` (all allowed projects) |
| `category` | string | `""` |
| `limit` | int | `10` |
| `mode` | string | `hybrid` (`keyword` \| `semantic` \| `hybrid`) |
| `as_of` | string | `""` — ISO date/time; returns claims valid at that instant (superseded included) |
| `ranker` | string | `""` → `MEMORY_RANKER` (`rrf` default \| `legacy`) |

- `keyword` — existing `tsvector` / `plainto_tsquery` path  
- `semantic` — local embedding + cosine distance (`<=>`)  
- `hybrid` — Reciprocal Rank Fusion of both lists (`k=60`, `MEMORY_RRF_K`), then bounded multipliers: verification (0.85–1.0), evidence/authority (0.8–1.0), stability-aware freshness (0.7–1.0). Importance is only a tie-breaker.

**Search honesty (2.2.0).** Every response has `answer_status` (`answered` | `no_confident_match`) and `confidence` (`reason`, `top_similarity`, `keyword_match`, `unknown_terms`, `named_unknown`, `thresholds`). On `no_confident_match`, `memories` is empty and `message` says "No confident match: I don't know"; weak hits, if any, are in `low_confidence_hits` with `low_confidence: true` and must not be used as answers. Thresholds: `CENTRALBRAIN_ABSTAIN_*` ([configuration.md](configuration.md)); calibration in [plan/phase9-search-honesty.md](plan/phase9-search-honesty.md).

Every result carries `why` (`ranker`, `score`, `keyword_rank`, `semantic_rank`, `semantic_similarity`, `multipliers`, `reasons`). Only claims valid now are returned unless `as_of` is set. When two results are joined by an open conflict, the loser gets `conflict_note` and moves to the end; different scopes keep both, labelled.

ACL is applied in SQL for all modes. When `MEMORY_AUTO_ENRICH=true`, response may include `evaluations`; with `MEMORY_AUTO_REASON_ON_SEARCH=true` and a non-empty `project`, also `cognitive` (`answer`, `grounded`, `confidence`, `supporting`) — fail-open via `enrichment_error`. Bots (`service` role) get the fast path by default (`CENTRALBRAIN_BOT_FAST_SEARCH`): no query rewrite, `evaluations`, `cognitive` or LLM compression, and the payload carries `fast_path: true`; results and ACL are the same.

### `memory_save`

Insert a durable memory. With `MEMORY_PROPOSE_ON_SAVE=true`, runs analyze + `apply_auto_safe` instead of a direct write.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `category` | string | required |
| `content` | string | required |
| `importance` | int 1–5 | `3` |
| `source` | string | `ai_inferred` |
| `scope` | string | `""` (project-wide) |
| `evidence` | list | `[{kind, ref, excerpt}]` — kinds in [data-model](data-model.md#memories) |
| `stability` | string | `""` → `moderate` (`stable` \| `moderate` \| `volatile`) |
| `valid_from` / `valid_until` | string | ISO timestamps; default now / open |

Confidence is derived from `source` (not a tool argument). `developer_confirmed` saves start `verified`. When any claim field is given, the direct write path is used (propose-on-save is skipped). Text that looks like a prompt injection is rejected for non-`developer_confirmed` sources. The response includes `conflicts` when the conflict engine opened links (never auto-supersedes).

### `memory_update`

| Arg | Type | Notes |
|-----|------|-------|
| `memory_id` | int | required |
| `content` | string | empty = unchanged |
| `importance` | string | empty = unchanged |
| `status` | string | empty = unchanged |
| `scope` / `stability` / `valid_until` | string | empty = unchanged |
| `evidence` | list | replaces the list when given |
| `reason` | string | stored on the version row |

### `memory_supersede`

Marks the old row `superseded` (`valid_until = effective_at`), sets `superseded_by`, inserts the replacement (`valid_from = effective_at`; copies project/category/importance/source/confidence) and writes version rows for both.

| Arg | Type |
|-----|------|
| `memory_id` | int |
| `replacement_content` | string |
| `reason` | string (optional) |
| `evidence` | list (optional) |
| `scope` | string (optional; default old scope) |
| `effective_at` | string (optional ISO; default now) |

### `memory_delete`

Hard-deletes a memory (row removed; FTS/embedding columns go with it).

| Arg | Type |
|-----|------|
| `memory_id` | int |

### `memory_analyze`

LLM (when `MEMORY_LLM_JUDGE=true`) or rules analyze, then **`apply_auto_safe`**: high-confidence durable **SAVE** may commit live when `MEMORY_EXTRACT_MODE=auto_safe`; otherwise inserts a pending draft. Returns outcome JSON (`auto_committed`, `draft_id` / `memory`, nested `decision`).

### `memory_draft_list` / `memory_draft_get` / `memory_draft_confirm` / `memory_draft_reject`

Human review queue. Confirm applies SAVE/UPDATE/SUPERSEDE from the draft (authority hard-stop). Reject discards.

### `memory_commit`

Explicit commit without a draft (legacy/agent). Prefer draft confirm for LLM proposals.

### `memory_extract`

Phase 4: extract durable candidates from a conversation excerpt via LangGraph (hybrid LLM + rules). **Does not write** memories or drafts.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `conversation` | string | required |
| `source` | string | `conversation` |
| `session_id` | string | `""` |

Returns `{ candidates, rejected_candidates, metadata, ... }`.

### `memory_ingest`

Phase 4: full LangGraph workflow — extract → Phase 3 analyze → `apply_auto_safe` (deploy default `auto_safe`). UPDATE/SUPERSEDE still draft; confirm with `memory_draft_confirm`.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `conversation` | string | required |
| `source` | string | `conversation` |
| `session_id` | string | `""` |

### `memory_reason`

Phase 5 LangGraph cognitive reasoning (read-only). Returns answer, supporting memories, conflicts, confidence, grounded flag. Never mutates memories. **Memory-only** (does not cite Modules).

| Arg | Type |
|-----|------|
| `project` | string |
| `question` | string |

### `search_engine`

Search Engine RAG (separate from Cognitive / `memory_reason`). Retrieves **Memories and Modules**, returns a grounded narrative answer with `supporting_memories` / `supporting_modules`, and **persists every Q&A** to `search_engine_logs`.

| Arg | Type |
|-----|------|
| `project` | string |
| `question` | string |

### `memory_feedback`

Optional explicit feedback on a memory. Never rewrites content. `incorrect` / `outdated` with a correction create a Phase 3 draft.

| Arg | Type | Notes |
|-----|------|-------|
| `memory_id` | int | required |
| `feedback` | string | `useful` \| `not_useful` \| `incorrect` \| `outdated` \| `irrelevant` |
| `reason` | string | optional (secret-scanned) |
| `correction_content` | string | optional candidate fact for incorrect/outdated |

### `memory_learning_status`

Learning metrics for a project. Set `evaluate=true` to run on-demand aggregation (may create **pending** proposals).

### `memory_learning_proposals` / `memory_learning_proposal_get`

List or fetch adaptive proposals (`ranking_adjustment`, `context_adjustment`, `maintenance_review`, …).

### `memory_learning_proposal_approve` / `memory_learning_proposal_reject`

Human gate: approve activates project policy (e.g. hybrid weights); reject is terminal. Never mutates memory content.

### `memory_evaluate`

Explainable evaluation signals: importance, confidence, authority, freshness, consistency, usage.

### `memory_link_create` / `memory_link_delete` / `memory_link_list` / `memory_link_find`

Postgres `memory_links` relationships: `related_to`, `supports`, `contradicts`, `depends_on`, `derived_from`, `supersedes`. Same-project only; ACL enforced.

### `memory_link_suggest`

AI proposes links for a project (suggestions only unless `create=true`). Never invents memory ids.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `memory_ids` | string | `""` (comma-separated; empty = sample active memories) |
| `create` | bool | `false` |
| `limit` | int | `30` |

### `memory_ai_curate`

LLM drafts UPDATE/SUPERSEDE replacement text as a **pending draft** (never live-commits).

| Arg | Type | Default |
|-----|------|---------|
| `content` | string | required |
| `project` | string | required |
| `category` | string | `decision` |
| `importance` | int | `4` |
| `preferred_action` | string | `SUPERSEDE` |
| `existing_memory_id` | int | `0` |

### `memory_ai_audit`

LLM reviews stale/conflict-flagged memories and creates pending UPDATE/SUPERSEDE/REVIEW drafts. `developer_confirmed` SUPERSEDE is forced to REVIEW.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `limit` | int | `30` |
| `persist_drafts` | bool | `true` |

### `memory_prune`

Human-gated store pruning. Scans the oldest active memories in a project and lists archive candidates with reasons and evaluation scores.

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `limit` | int | `30` (max 100 scanned) |
| `dry_run` | bool | `true` |

A memory is a candidate when any of these holds:

- stale — freshness `< 0.35` (see `MEMORY_FRESHNESS_HALF_LIFE_DAYS`)
- low value — usage `≤ 0.25` and importance `≤ 2`
- conflicts with a **newer** active memory

Response: `scanned`, `candidates` (`memory_id`, `reasons`, `evaluation`, …), `protected_ids`, `dry_run`; with `dry_run=false` also `applied` (`archived_ids`, `skipped`, `restore_hint`).

**Safety guarantees**

- `dry_run=true` (default) is read-only.
- Archive only: `dry_run=false` sets `status="archived"`. It never deletes and never edits content, importance, links or embeddings.
- Protected: `source="developer_confirmed"` or `importance ≥ 4` are never candidates, and are re-checked (skipped) at apply time.
- Audited: each archive writes a `memory_decisions` row (`action="ARCHIVE"`) with reasons and evaluation scores.
- Archived memories drop out of `memory_context` and normal search (like superseded ones).
- **Restore:** `memory_update(memory_id, status="active")`.

No schema migration is needed — `archived` is an existing memory status.

## 2.0 claim tools

Memories are versioned, evidence-backed claims. Memory content is **data, not instructions**: every prompt wraps it in `<memory id=…>` blocks.

### `memory_history`

`memory_history(memory_id)` → `{memory_id, current_id, chain, versions}`: the supersession chain (oldest → newest, both directions) plus every `memory_versions` row (`change_kind`, `reason`, `actor_user_id`, snapshot).

### `memory_verify`

| Arg | Type | Default |
|-----|------|---------|
| `memory_id` | int | required |
| `status` | string | `verified` (`unverified` \| `verified` \| `disputed`) |
| `evidence` | list | appended (deduped) |
| `reason` | string | `""` |

Sets `last_verified_at` (resets freshness). Verified claims rank higher and win open conflicts.

### `memory_conflicts` / `memory_conflict_resolve`

`memory_conflicts(project, status="open"|"resolved"|"dismissed"|"all")` lists `contradicts` links opened by the conflict engine with `kind` (`supersede_candidate` / `scope_split` / `contradicts`), `reason`, `newer`, `older`, and pending SUPERSEDE draft ids.

`memory_conflict_resolve(link_id, resolution, keep_id=0, scope_newer="", scope_older="", reason="")`:

- `supersede` — `keep_id` (default newer) wins; the other is marked superseded (no duplicate row); pending conflict drafts are confirmed.
- `scope_split` — assign different scopes so both stay valid.
- `dismiss` — not a real conflict; drafts rejected.

Detection runs fail-open after `memory_save`, draft confirm and auto-safe commits (`MEMORY_CONFLICT_DETECT`, threshold `MEMORY_CONFLICT_DETECT_THRESHOLD` = 0.72, optional LLM refine `MEMORY_CONFLICT_LLM`).

### Eval lab: `eval_question_save` / `eval_question_list` / `eval_question_delete` / `eval_run` / `eval_run_list`

- `eval_question_save(project, question, expected_memory_ids=[...] | expect_unknown=true, tags=[], question_id=0)` — golden question (update when `question_id` set).
- `eval_run(project, ranker="rrf"|"legacy", mode="hybrid", k=10)` — runs every question; returns and stores `metrics`: `recall@1/3/5/10`, `precision@5`, `mrr`, `citation_coverage`, `idk_accuracy` (share of `expect_unknown` questions where search abstained, same rule as `memory_search`), `false_abstain_rate` (answerable questions where search abstained; counted as misses in recall/MRR), `latency_ms_p50/p95/mean`, plus project health `duplicate_rate`, `contradiction_rate`, `stale_rate`, `auto_save_precision`.
- `eval_run_list(project)` — recent runs. Weekly runs (2.2.0, `CENTRALBRAIN_EVAL_SCHEDULE`) carry `config.trigger = "weekly"`. UI: **Eval lab** (`/eval`). CI gate: `scripts/run_eval.py --project X --ranker both --fail-under recall5=0.7`.

### `memory_reprocess` / `memory_reprocess_status` (super_admin)

`memory_reprocess(project="", steps=[...], dry_run=true)` starts a background job upgrading existing memories (`project=""` = all projects). Steps run in this order:

| Step | What it does |
|------|--------------|
| `backfill` | validity, `developer_confirmed` → verified, category-based stability for pre-2.0 rows, author from decisions/drafts; version `reprocess_backfill` |
| `embeddings` | re-embed only missing / failed / stale / other-model vectors |
| `llm_enrich` | LLM infers scope / stability / evidence kind (purpose `reprocess`); fills empty/default fields only; on `developer_confirmed` rows fills scope / stability but never adds evidence; below `MEMORY_REPROCESS_MIN_CONFIDENCE` (0.7) skipped; LLM evidence capped at `code_change` authority; version `reprocess_enrich`. Skipped with a note when no LLM is configured |
| `conflicts` | runs the conflict engine over active memories (links + drafts only) |
| `quality` | recomputes evaluation `quality` / freshness / evidence into `memory_learning_profiles` |

Default steps: `backfill`, `embeddings`, `conflicts`. One queued/running job per project; an all-projects job blocks per-project jobs (409 on the API). `memory_reprocess_status(job_id)` returns progress, counters and per-step summary; `cancel=true` requests cancellation; `job_id=0` lists recent jobs. Same runner: Projects page buttons, `POST /api/admin/reprocess`, `scripts/reprocess.py`.

## Module tools

Reusable feature packs (metadata + files). Use these to **store** a full feature and later **copy it into another project**.

### `module_list`

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `category` | string | `""` |
| `status` | string | `active` |

Returns summaries (no file bodies).

### `module_search`

Hybrid / semantic / keyword search over active modules (FTS + pgvector embeddings on metadata/search_text).

| Arg | Type | Default |
|-----|------|---------|
| `query` | string | required |
| `project` | string | `""` |
| `category` | string | `""` |
| `limit` | int | `10` |
| `mode` | string | `hybrid` (`keyword` \| `semantic` \| `hybrid`) |

### `module_get`

Full module + all files. Agents write each `path`/`content` into the target repo and follow `incorporate_notes`.

| Arg | Type |
|-----|------|
| `module_id` | int |

### `module_plan`

LLM incorporate plan (file map, adaptations, conflicts, checklist). Read-only; does not write files.

| Arg | Type | Default |
|-----|------|---------|
| `module_id` | int | required |
| `target_stack` | string | `""` |
| `target_notes` | string | `""` |

### `module_save`

Create metadata only (then add files with `module_file_save`).

| Arg | Type | Default |
|-----|------|---------|
| `project` | string | required |
| `slug` | string | required (e.g. `jwt-auth`) |
| `title` | string | required |
| `category` | string | required |
| `stack` | string | required |
| `description` | string | `""` |
| `version` | string | `1.0.0` |
| `incorporate_notes` | string | `""` |

### `module_update`

Empty strings leave fields unchanged.

| Arg | Type |
|-----|------|
| `module_id` | int |
| `title`, `description`, `category`, `stack`, `version`, `incorporate_notes`, `status`, `slug` | optional |

### `module_file_save`

Add or replace a file by relative POSIX path (max 50 MB, 100 files/module).

| Arg | Type | Default |
|-----|------|---------|
| `module_id` | int | required |
| `path` | string | required |
| `content` | string | required |
| `kind` | string | `code` |

### `module_file_delete`

| Arg | Type |
|-----|------|
| `module_id` | int |
| `file_id` | int |

### `module_delete`

Hard-deletes module and all files (cascade).

| Arg | Type |
|-----|------|
| `module_id` | int |

## Bot tools (2.5.0)

### `whoami`
Username, role, teams, spaces with your role; for bots also team, responsible
person, purpose, default project, status, limits and the write policy. Always
allowed, even with a tool allow-list.

### `team_list`
Admins: every team. Everyone else: their own teams.

### `agent_context`
`project` (optional; bots default to their default project), `focus`. One
compact briefing: private space → team spaces → project → Studio. Only spaces
you can read. Read-only.

### `memory_promote`
`memory_id`, `target`. Copy a memory into another space (Editor on the target).
Bots promoting into client/shared spaces create a draft for review.

## Company tools (3.0.0)

### `company_ask`
`question`. Searches every space you may read; returns a cited extractive answer or
"I don't know" (`status: dont_know`). Drafts are never used.

### `client_record`
`client` (space name). The client record (account fields) plus facts computed from
confirmed memories. Read-only.

## Code graph tools (3.3.0)

Read-only; you only ever see code from spaces you may read. An entity in another space is reported as not found.
Entities are cited as `C-<id>`. See [code-graph.md](code-graph.md).

### `code_search`
`query`, `space` (optional; default: every space you may read), `kinds` (comma-separated, e.g.
`controller,api_endpoint`), `limit`. Matches names, qualified names, paths and endpoint routes; exact names first.

### `code_entity_get`
`entity` (`C-123`), `limit`. The entity with its outgoing and incoming edges grouped by kind, plus how many
memories link to it (and how many of those links are stale).

### `code_graph_query`
`entity`, `direction` (`out` / `in` / `both`), `edge_kinds` (e.g. `calls,uses`), `depth` (1-2), `limit`.

### `code_impact`
`entity`, `depth` (1-4), `limit`. What depends on it (callers, users of a table or EF context, implementers,
injectors), grouped by kind, plus the endpoints exposed by any controller reached. "Which endpoints touch table X?"

### `code_changes`
`space`, `source`, `runs`. Recent index runs with files added / modified / removed.

### `code_source_status`
`space`. Sources, entity counts by kind, edges, stale memory links, last runs.

### `code_communities` / `code_god_nodes`
`space`, `limit` (and `kinds` for god nodes). Clusters of closely connected code, and the most connected
classes / controllers / tables.

### `code_endpoints`
`space`, `query` (route or path), `authorize` (`yes`/`no`), `filter_attr` (e.g. `SuperAccess`), `verb`, `limit`,
`offset`. HTTP endpoints with route, verbs, `[Authorize]` and filter attributes.

## Memory ↔ code links (3.4.0)

### `memory_code_link` (write)
`memory_id`, `entity` (`C-123`), `relation` (`mentions` / `implements` / `verified_by`). The entity must be in the
memory's space. Linking an existing link again re-verifies it (clears "stale"). The memory is never edited.

### `memory_code_unlink` (write)
`memory_id`, `entity`, `relation` (optional; default all relations).

### `memory_code_links`
`memory_id`. Linked entities with `stale` / `stale_reason` / `removed`.

### `code_link_suggest`
`memory_id`, `limit`. Proposed links: entities in the memory's space whose exact name (or route) appears in the
memory text. Proposals only; nothing is linked until `memory_code_link` is called.

### `code_stale_links`
`space`, `limit`. "Needs review": memories whose linked code changed (file modified) or disappeared since linking.

`company_ask` (and `/api/ask`, `/ask`) also return `code`: entities the question names, as `C-<id>`, from spaces you
may read. They never change the memory answer: "I don't know" stays "I don't know".

### `memory_admission_check`
`project`, `category`, `content`, `source`, `scope`, `evidence`. Dry-runs the Memory Firewall (3.7.0) and saves
nothing: `outcome` (admit / draft / reject), `quality`, `duplicate_of`, `related`, and every stage (secret,
sensitive, normalize, duplicate, contradiction, scope, evidence, quality, approval) with verdict and reason.
`memory_save` runs the same pipeline: reject returns an error, draft returns the draft id.
REST: `POST /api/firewall/check` (same body).

### `module_manifest_get` / `module_manifest_save` (3.9.0)
`module_id` (+ `manifest`). Fields: `version`, `stacks`, `project_types`, `dependencies` (`kind:name`),
`required_config` (keys only), `db_changes` [{action: create_table|alter_table|drop_table|create_procedure|
alter_procedure, name}], `api_changes` ("POST Order/Create"), `provides` (`class:OrderService`, `db_table:tbl_order`),
`known_conflicts`, `install_steps`, `remove_steps`, `tests`, `changelog`. `checksums` are computed; `checksum_drift`
lists files changed since the manifest was saved.

### `module_compat_check` (3.9.0)
`module_id`, `project`. Read-only, against the space's code graph: `compatible` (true / false / null without a code
map), `conflicts` (name_clash, db_exists, route_clash, stack, known_conflict; each with the existing `C-<id>`),
`missing` (dependency, db_missing, config_key), `files_touched`, `new_files`, `migration_required`,
`detected_stacks`. Installs nothing.

### `memory_learning_proposal_replay` (3.9.0)
`proposal_id`. Runs the space's golden questions with current vs proposed settings and attaches `eval_replay`
(`current`, `proposed`, `delta`, `affected_queries`, `expected_benefit`, `regression_risk`, `ok`, `problems`).
`memory_learning_proposal_approve` refuses without a fresh passing replay.

## Resources and prompts (3.8.0)

Resources (`resources/templates/list`, `resources/read`), read with your permissions:

| URI | Content |
|---|---|
| `project://{project}/context` | Compact context pack (JSON, same as `memory_context`) |
| `project://{project}/architecture` | Active architecture memories, each `[M-<id>]` (markdown) |
| `project://{project}/active-decisions` | Active decisions and conventions, each `[M-<id>]` |
| `memory://{memory_id}` | One memory (JSON) |
| `code://{ref}` | One code entity `C-<id>` with neighbours (JSON) |

Prompts (`prompts/list`, `prompts/get`): `project-bootstrap(project)`, `architecture-review(project, proposal)`,
`debug-with-memory(project, symptom)`, `prepare-change-plan(project, change)`.

### `task_start` / `task_get` / `task_list` / `task_cancel`
Long jobs as handles. `task_start(kind, project, params)` returns `{task_id, status: queued, poll}`; `task_get`
returns status (`queued`, `running`, `succeeded`, `failed`, `cancelled`, `interrupted`), progress and result. Kinds:
`eval_run`, `prune_scan` (dry run), `ai_audit` (drafts only), `pii_report` (counts only). You see your own tasks, or
all tasks in spaces you administer. REST: `/api/tasks`, `/api/tasks/{id}`, `/api/tasks/{id}/cancel`.

### Grounded answers (3.6.0)
`company_ask`, `ask` and `reason` (and `/api/ask`) return `answer_structure`, format `known-evidence-unknown/1`:
`known` [{claim, cites}], `evidence` [{id, kind, space, category, excerpt, verification, updated_at, source}], `unknown`
[strings], `contradictions`, `unsupported` (answer sentences with no citation) and `confidence`. "I don't know"
answers have an empty `known`. Turn off with `CENTRALBRAIN_GROUNDED=off`.

## Categories

`architecture`, `decision`, `convention`, `database`, `api`, `bug`, `business_rule`, `infrastructure`, `preference`, `workflow`

## Module categories / stacks / file kinds

- **Categories:** `auth`, `ui`, `api`, `database`, `crud`, `integration`, `workflow`, `other`
- **Stacks:** `csharp`, `python`, `typescript`, `sql`, `mixed`, `other`
- **File kinds:** `code`, `ui`, `docs`, `config`, `test`
- **Module statuses:** `active`, `archived`

## Sources → confidence

| Source | Confidence |
|--------|------------|
| `developer_confirmed` | 0.95 |
| `project_file` | 0.90 |
| `conversation` | 0.70 |
| `ai_inferred` | 0.50 |

## Statuses

`active`, `superseded`, `archived`  
Normal context/search return **active** only.

## Cursor usage tips

1. At the start of work on a repo, call `memory_context` with the project name (use `context_text` for a compact brief)
2. For “how did we solve X?” style questions, call `memory_search` with natural language (default **hybrid**)
3. Use `mode=keyword` for exact symbols; `mode=semantic` for meaning-only
4. For AI-inferred facts: `memory_analyze` → review decision → `memory_commit` (analyze never writes)
5. Prefer `developer_confirmed` / `memory_save` when the human affirms a fact
6. Use `memory_supersede` (or analyze→SUPERSEDE) when a decision changes
7. To reuse a feature pack: `module_search` → `module_get` → write files into the other project using `incorporate_notes`
8. To store a new pack: `module_save` then one or more `module_file_save` calls

## Example tool calls

See [examples-acme.md](examples-acme.md).

### Path lookup (3.10.0)

`code_path(space, start, end, max_hops=6)` — undirected shortest path over `code_edges` in one
space. `start` and `end` may be a C-id, qualified name, or fuzzy name. Ambiguous names return
`candidates` instead of a path. Each hop is `--kind-->` or `<--kind--`. Citations are `file:line`.
Same RBAC as the other `code_*` tools (`memory.read`, plus the space ACL). Also available as
`GET /api/code/path?project=&from=&to=`.

## People directory (4.0.0)

`people_search(q="", team="", project="", status="", limit=50)` and
`people_get(person_id)` list or fetch directory records the caller may see.
Permission: `MEMORY_READ`. Hidden records are not found. Writes are not
exposed as MCP tools in 4.0.0 (use the UI or `POST`/`PATCH /api/people`).
See [people.md](people.md).

## Optional SSO (4.6.0)

No MCP change. SSO (off by default) applies only to web UI sign-in; MCP and the
JSON API keep using bearer tokens. See [sso.md](sso.md).
## Analytics (4.5.0)

No MCP tool: analytics are an org-admin web/API view only (`/admin/analytics`,
`/api/analytics`). See [analytics.md](analytics.md).
## Notifications (4.4.0)

`notifications_list(unread_only=True, limit=50)` returns your own in-app
notifications; `notifications_mark_read(notification_id=0)` marks one (or all,
with 0) as read. Other users' notifications are never visible. No external
sends. See [notifications.md](notifications.md).
## SOP playbooks (4.3.0)

`playbooks_search(q="", project="", limit=50)` and
`playbooks_get(playbook_id=0, project="", slug="", version=0)` read playbooks in
spaces the caller may read (`MEMORY_READ`; readers get published versions only).
`playbooks_save(project, title, body, playbook_id=0, slug="", summary="", publish=False)`
creates a playbook or adds a version (`MEMORY_WRITE`, people only). Cite a
playbook as `playbook:<slug>@v<N>`. See [playbooks.md](playbooks.md).
## Meeting ingest (4.2.0)

`meetings_search(q="", project="", limit=50)` and `meetings_get(meeting_id)`
read meetings in spaces the caller may read (`MEMORY_READ`).
`meetings_ingest(project, text, title="", occurred_on="", source_name="", media_type="")`
stores txt / md / WEBVTT text in a space the caller may write (`MEMORY_WRITE`,
people only, not bots). Extracted decisions and action items are pending
drafts; nothing becomes a memory until a person confirms it. See
[meetings.md](meetings.md).
## Decision log (4.1.0)

`decisions_search(q="", project="", status="", limit=50)` and
`decisions_get(decision_id)` list or fetch decisions in spaces the caller may
read. `decisions_save(...)` creates or updates a decision (`MEMORY_WRITE`).
Hidden ids are not found. Citations the caller cannot read are stripped.
See [decisions.md](decisions.md).

