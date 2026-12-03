# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
The single version string is `[project].version` in `pyproject.toml`, kept in
sync with `central_brain.__version__`. See [docs/releasing.md](docs/releasing.md)
for how to cut a release and tag local images.

## [4.6.0] - 2026-12-02

Optional OIDC single sign-on (Company-brain Wave B).
**Off by default. No migration.**

### Added
- `/sso/login`, `/sso/callback` (404 unless `CENTRALBRAIN_SSO=on` and fully
  configured), `/api/sso/status` (org admins), "Sign in with SSO" button only when enabled.

### Security
- Code flow + PKCE (S256), state, nonce; ID token verified via issuer JWKS (iss, aud,
  exp, iat, nonce); `email_verified` required; must match exactly one existing active
  human user; no auto-provisioning; bots never; separate signed HMAC session cookie;
  no token issue/rotation. Audit `sso.login` / `sso.denied` (no email or claims).

## [4.5.0] - 2026-12-02

Admin analytics (Company-brain Wave B). **No migration.**

### Added
- `/admin/analytics` and `/api/analytics` (org admins only): question volume,
  abstain ("I don't know") rate, breakdowns by space, person, surface and day,
  LLM usage, latest eval per space, unanswered topics.

### Fixed
- Notifications nav link now shown to non-admin users (4.4.0 showed it only to org admins).

### Security
- Aggregates only; no question text, answers, emails or snippets. Topic words are
  PII-masked, digit/secret-like words dropped, and need 3+ questions from 2+ people.

## [4.4.0] - 2026-12-02

In-app notifications (Company-brain Wave B).
Migration `0014_notifications` (additive; rollback-stamp `0013_playbooks`).

### Added
- Notification center (`/notifications`, `/api/notifications`, MCP
  `notifications_list` / `notifications_mark_read`) for drafts awaiting review,
  stale memory→code links, due meeting action items, and eval regressions.

### Security
- Per-login only; generated from spaces the person can write (eval regressions:
  admins). No external sends of any kind.

## [4.3.0] - 2026-12-02

SOP playbooks (Company-brain Wave B).
Migration `0013_playbooks` (additive; rollback-stamp `0012_meetings`).

### Added
- Versioned step-by-step playbooks per space: draft, publish, retire. UI
  `/playbooks`, HTTP `/api/playbooks`, MCP `playbooks_search`, `playbooks_get`,
  `playbooks_save`.
- `company_ask` can answer from published playbooks and cites
  `playbook:<slug>@vN`; with memory answers they appear as extra sources.

### Fixed
- The `/ask` page no longer fails when an answer includes decision sources.

### Security
- Drafts and retired playbooks are hidden from readers; other spaces return 403
  or 404. Secrets and prompt-injection text are refused.

## [4.2.0] - 2026-12-02

Meeting ingest (Company-brain Wave B).
Migration `0012_meetings` (additive; rollback-stamp `0011_decisions`).

### Added
- Paste or upload meeting notes / transcripts (txt, md, vtt, docx), stored as
  normalized text and searchable. UI `/meetings`, HTTP `/api/meetings`, MCP
  `meetings_search`, `meetings_get`, `meetings_ingest`.
- Decisions and action items (owner, due date) are extracted by fixed rules and
  saved as pending drafts that a person confirms. A decision item can be turned
  into a proposed decision.

### Security
- The Memory Firewall screens the raw text before extraction; secrets and
  prompt injection refuse the ingest. Space isolation as for decisions; bots
  and read-only users cannot ingest.

## [4.1.0] - 2026-11-24

Decision log (Company-brain Wave B).
Migration `0011_decisions` (additive; rollback-stamp `0010_people`).

### Added
- First-class decisions: title, date, rationale, optional decided-by person,
  status (`proposed` / `accepted` / `superseded` / `deprecated`), optional
  `supersedes_id`, and citations (memory, code, doc, url, playbook).
- UI at `/decisions` and `/decisions/{id}`, HTTP `/api/decisions`, MCP tools
  `decisions_search`, `decisions_get`, and `decisions_save`.
- `company_ask` attaches related accepted decisions as extra citations. The
  memory ranker and the "I don't know" path are unchanged.

### Security
- Space isolation matches other memory-scoped tools: anonymous callers get 401,
  an explicit project the caller cannot access is 403, a hidden id is 404.
  Citations to memories or code the caller cannot read are stripped. Firewall
  and grounding are unchanged.

## [4.0.0] - 2026-11-24

People directory, the first Company-brain Wave B checkpoint.
Migration `0010_people` (additive; rollback-stamp `0009_code_graph`).

### Added
- People records: display name, role/title, status (`active` / `former`), email,
  notes, optional link to a login (not service accounts). Team and project
  relationships, plus manual expertise topics. Existing non-service users are
  backfilled. New human logins get a directory row automatically.
- Derived “who knows what” from memories the person created and from their
  memory↔code links, limited to spaces the caller can read.
- UI at `/people` and `/people/{id}`, HTTP `/api/people`, MCP tools
  `people_search` and `people_get`. Writes go through the UI/API (org admin, or
  a space admin for projects they admin).

### Security
- Project and team isolation: hidden people 404. Anonymous callers get 401.
  Service accounts cannot write. Notes use the existing secret-looking-text
  check. Firewall and grounding are unchanged.

## [3.10.0] - 2026-11-24

Path lookup and interactive graph view on the Code pages. No migration.

### Added
- Shortest-path lookup between two code entities over `code_edges` (undirected, default max 6 hops,
  cap 12). Hops are reported Graphify-style (`--uses-->`, `<--references--`). Names resolve by
  C-id, qualified name, or fuzzy match, with disambiguation candidates when the name is ambiguous.
  Citations are `file:line` like the other `code_*` tools.
- MCP tool `code_path`, and HTTP `GET /api/code/path?project=&from=&to=` (also
  `/api/code-graph/path` and `/api/code-graph/{space}/path`).
- Interactive neighborhood graph on each entity page (1–2 hops, cap 80 nodes) and a Path form at
  `/code/{space}/path` that highlights the route. Click a node to open its entity page. Uses the
  already-vendored vis-network build (no CDN).

### Security
- Same RBAC and project isolation as the other `code_*` tools: anonymous callers get 401, and users
  without access to the space get nothing (403 on an explicit space, empty/not-found otherwise).
  Firewall and grounding are unchanged.

## [3.9.2] - 2026-11-24

Patch: keep the pgvector ``Vector`` coercion from 3.9.1, leave MMR off by default. No migration.

3.9.1 was deployed and then rolled back: converting embeddings meant MMR actually ran, and that
dropped Recall@5 on the evaluation set from 0.8182 to 0.6818 (MRR 0.7231 to 0.6928). IDK stayed 0.95.
The Vector fix itself was correct (0 ``MMR skipped`` lines).

### Changed
- ``MEMORY_R2_MMR_LAMBDA`` defaults to 1.0 (off), matching the 3.9.0 ranking. Set it below
  1.0 to turn MMR on; 0.85 is the designed value but it does not yet pass the eval gate.

## [3.9.1] - 2026-11-24

Patch: Retrieval 2 MMR works with pgvector ``Vector`` embeddings. No migration.

### Fixed
- Maximal marginal relevance no longer skips every search when memory embeddings come back as a
  pgvector ``Vector`` (that type is not iterable, so ``list(embedding)`` raised and the diversity
  step failed open). Embeddings are coerced with ``to_list()`` / ``tolist()`` first.

### Changed
- Weekly eval baseline (``CENTRALBRAIN_EVAL_BASELINE``) is now Recall@5 0.818, Recall@10 1.0,
  MRR 0.723, IDK 0.95, matching the r2 numbers.

## [3.9.0] - 2026-11-24

Phase 13.5: module intelligence and controlled learning. No migration. Nothing installs or activates by itself.

### Added
- Module manifest (`central_brain/intelligence/module_intel.py`), stored with the module as `module.manifest.json`:
  version, stacks, project types, dependencies, required config (keys only; values are refused), DB changes, API
  changes, provides, known conflicts, install/remove steps, tests, checksums (sha256 per file, recomputed on save;
  `checksum_drift` lists files changed since), changelog. MCP `module_manifest_get` / `module_manifest_save`.
- `module_compat_check(module_id, project)`: read-only check against the space's code graph. Returns
  `compatible` (yes / no, or `null` when the space has no code map), conflicts (name clash such as an existing
  `Customer` class, table already exists, route clash, stack mismatch, known conflicts; each cites `C-<id>`),
  missing dependencies and config keys, files touched, new files, `migration_required`.
- Learning proposals with eval replay: `memory_learning_proposal_replay` (and a "Run eval replay" button on the
  Learning page, task kind `learning_replay`) runs the space's golden set with current vs proposed settings
  (applied for that run only, never stored) and attaches current vs proposed Recall@5 / MRR / IDK, affected queries,
  expected benefit and regression risk.

### Fixed
- Memory Firewall `secret` stage also blocks plain-language secrets ("the SMTP password is Xk9#pLq2vR7"), found by
  the 3.7.0 smoke test; the key=value detectors missed them.

### Changed
- Approving a ranking / context / retrieval / relationship / freshness proposal now needs a fresh replay (same
  proposal fingerprint) with no Recall@5 or MRR drop and IDK accuracy ≥ 0.9. `CENTRALBRAIN_LEARNING_REPLAY=off`
  removes the requirement. Approval still needs Project admin; nothing activates without it.

## [3.8.0] - 2026-11-24

Phase 13.4: MCP resources, prompts and long jobs as tasks. No migration. MCP SDK stays 1.30.0 with stateless
HTTP (2.x renames FastMCP and removed the experimental Tasks API; tasks here are our own handles).

### Added
- MCP resources (read with your normal permissions; a space you cannot read is "not found"):
  `project://{project}/context`, `project://{project}/architecture`, `project://{project}/active-decisions`,
  `memory://{memory_id}`, `code://{ref}`.
- MCP prompts: `project-bootstrap`, `architecture-review`, `debug-with-memory`, `prepare-change-plan`. They only
  point at tools and resources; they never contain memory content.
- Tasks (`central_brain/runtime/tasks.py`): `task_start` returns a handle at once; `task_get`, `task_list`,
  `task_cancel`. Kinds: `eval_run` (eval.run), `prune_scan` (dry run), `ai_audit` (drafts only), `pii_report`
  (counts only); each needs the same permission as the tool it replaces. Handles live in `runtime_jobs`
  (`task:<kind>`); tasks left running at a restart are marked `interrupted`. Workers: `CENTRALBRAIN_TASK_WORKERS`
  (default 2).
- REST: `GET/POST /api/tasks`, `GET /api/tasks/{id}`, `POST /api/tasks/{id}/cancel`.

## [3.7.0] - 2026-11-24

Phase 13.3: the Memory Firewall admission pipeline. No migration.

### Added
- `central_brain/intelligence/firewall.py`: one named pipeline for every new memory, in order: `secret` →
  `sensitive` (personal data, prompt injection) → `normalize` → `duplicate` (exact = reject, near ≥ 0.95 = review)
  → `contradiction` (warn; the normal conflict flow still runs) → `scope` (space, permission, category) →
  `evidence` → `quality` (score, floor 0.35) → `approval` policy. Outcome `admit`, `draft` (a person confirms) or
  `reject`. Human sources (`developer_confirmed`, `project_file`) save live after review-level findings; other
  sources become drafts.
- Wired into `memory_save` (MCP), `/api/save` (422 reject, 202 draft) and the new-memory form. A permission block
  stays a 403.
- Dry run, saves nothing: MCP tool `memory_admission_check` and `POST /api/firewall/check` (write permission on the
  space).
- Audit `firewall.reject` / `firewall.draft` / findings: stage names, quality and surface only, never the content.

### Notes
- `CENTRALBRAIN_FIREWALL=report` reports only (the old hard refusals for secrets and prompt injection still apply).

## [3.6.0] - 2026-11-24

Phase 13.2 (Retrieval 2): grounded Known / Evidence / Unknown answers with citations. No migration.

### Added
- `central_brain/intelligence/grounded.py`: every answer from `company_ask`, the search pipeline (`ask`) and
  `reason` now carries `answer_structure` (`format: "known-evidence-unknown/1"`): `known` (claims, each with the
  `M-`/`MOD-`/`C-` ids that support it), `evidence` (cited memories with verification status and validity),
  `unknown` (query terms nothing covers, and the "I don't know" case), `contradictions` (contradicts links between
  cited memories), `unsupported` (answer sentences without a citation) and a `confidence` label.
- Synthesis prompts ask for the sections Known (every sentence cited) / How it works / Incorporate / Unknown.
- Eval lab metrics `claim_support`, `unsupported_claim_rate`, `idk_known_leak` (an "I don't know" answer must have
  no Known claims).
- The Ask page shows the Known / Evidence / Unknown blocks.

### Notes
- `CENTRALBRAIN_GROUNDED=off` removes `answer_structure` (answers otherwise unchanged). Retrieval is untouched, so
  Recall@5 / MRR / IDK are the 3.5.0 numbers.

## [3.5.0] - 2026-11-24

Phase 13.1 (Retrieval 2): local reranker, MMR and graph/code expansion. No migration.

### Added
- Ranker `r2` (`central_brain/intelligence/retrieval2.py`): RRF pool (30) → local cross-encoder rerank
  (fastembed `Xenova/ms-marco-MiniLM-L-6-v2`, Apache-2.0, cached under `/data/.fastembed`, no cloud calls) fused
  with the RRF order by weighted reciprocal rank → MMR diversity over memory embeddings → graph expansion
  (linked memories after position 8; never `contradicts`/`supersedes`; only readable, currently valid memories) →
  `why.code_refs` from memory ↔ code links. Each stage fails open to the previous order.
- `why` gains `rerank_score`, `r2_position`, `stages`, `expanded_from`, `relationship`, `code_refs`.
- Eval lab "both" now runs `rrf`, `legacy` and `r2`; the weekly eval uses the active ranker.
- Reranker pre-warm at startup (with the embedding pre-warm).

### Changed
- Default ranker is now `r2` (`MEMORY_RANKER=rrf` reverts). On a 31-question golden set: Recall@5 0.7273 → **0.8182**, MRR 0.6903 → **0.7231**, citation coverage 0.7273 → 0.8182, IDK 0.95 → 0.95,
  false abstain 0.0. Eval p95 latency 76 ms → ~0.7 s (CPU rerank of 30 candidates).

## [3.4.0] - 2026-11-24

Phase 12.4 (code graph, step 4 of 4): memory ↔ code links, staleness review, code citations and the Code pages.
No migration (uses `memory_code_refs` from 0009).

### Added
- `memory_code_link` / `memory_code_unlink` (write on the memory's space; same-space only; re-linking re-verifies a
  stale link), `memory_code_links`, `code_link_suggest` (proposals only), `code_stale_links` ("needs review").
- REST: `/api/memories/{id}/code-links` (GET/POST/DELETE), `/api/memories/{id}/code-suggestions`,
  `/api/code-graph/{space}/stale-links`.
- Company Q&A returns `code`: entities the question names (`C-<id>`), only from readable spaces; the memory answer
  and "I don't know" are unchanged.
- Code pages: `/code`, `/code/{space}` (sources, runs, search, endpoints table with auth/filter filters, needs
  review, most connected), `/code/entity/C-<id>` (edges, impact, linked memories, link form). Sidebar: Code.

## [3.3.0] - 2026-11-24

Phase 12.3 (code graph, step 3 of 4): `code_*` MCP tools and read API. No migration.

### Added
- MCP tools (read; only spaces you may read): `code_search`, `code_entity_get`, `code_graph_query` (depth ≤ 2),
  `code_impact` (reverse edges + affected endpoints), `code_changes`, `code_source_status`, `code_communities`,
  `code_god_nodes`, `code_endpoints` (route / `[Authorize]` / filter attribute / verb filters).
- REST mirrors under `/api/code-graph/...` (search, entity, neighbors, impact, changes, communities, god-nodes,
  endpoints); RBAC entries for every tool and route.
- Entities are cited as `C-<id>`. An entity in a space you cannot read is reported as "not found", exactly like a
  missing id, so ids cannot be probed across spaces.

## [3.2.0] - 2026-11-23

Phase 12.2 (code graph, step 2 of 4): the client-side code indexer. No migration.

### Added
- `code_indexer` package (`python -m code_indexer index <dir> --space X --source Y [--out F] [--push URL]`), installed
  from `requirements-indexer.txt` on the PC and never in the server image:
  - Graphify adapter: guarded subprocess (venv-only `PATH`, scrubbed env, no LLM backend, git and network blocked),
    field whitelist, kind derivation, stable `gfy:` ids.
  - Our enrichers: ASP.NET controllers and endpoints (routes, verbs, `[Authorize]`, custom filter attributes such as
    `SessionExpire`/`SuperAccess`), DI (constructor injection, `Add*`/`RegisterType` bindings), EF (DbSet,
    `[Table]`, `ToTable`, EDMX tables and procedures), real "uses EF context" edges, NuGet dependencies, config keys only.
  - Own SHA-256 manifest: `snapshot_id`, file changes and `--incremental`; communities (Louvain) with god nodes.
  - `.cshtml`/`.razor` views excluded by default (`--include-views` to add); generated `*.Designer.cs`, `*.min.js`,
    `bin/obj/packages` skipped.
  - `--push` uploads gzip with a token from `--token-file`/`CENTRALBRAIN_TOKEN` (never printed).
- Ingest endpoint accepts `Content-Encoding: gzip` (16 MB compressed, 64 MB inflated, zip-bomb safe).
- `docs/code-graph.md` (exactly what leaves the PC), `NOTICE` (Graphify Apache-2.0, client only).

### Notes
- Acme `ACME_Web`: 1,130 code files, 25,102 entities, 44,174 edges, 256 communities in 12 s (Graphify 7.7 s).

## [3.1.0] - 2026-11-23

Phase 12.1 (code graph, step 1 of 4): schema and ingest. The feasibility spike was a GO.

### Added
- Migration `0009_code_graph` (additive): `code_sources`, `code_index_runs`, `code_entities`, `code_edges`
  (with `confidence_label` EXTRACTED / INFERRED / AMBIGUOUS), `code_communities`, `code_file_changes`,
  `memory_code_refs` (with a `stale` flag).
- Ingest of `centralbrain.code-graph/1` payloads per space: `POST /api/code-graph/{space}/ingest`, in-container CLI
  `python -m central_brain.code_graph.ingest_file`, `GET /api/code-graph/{space}/status`. Full and incremental modes,
  idempotent upserts, soft removal, git-free file-change history, stale marking of memory↔code links.
- Validation: kind/edge whitelists, length caps, any value/body-like attribute refused, secret-looking labels
  dropped, PII in names and paths redacted. Write on the space required (bots included); status needs read.
- Golden fixture `tests/fixtures/graphify/` (Graphify 0.9.118 output and the contract payload, with dummy secrets
  that must never appear) and G0 spike scripts in `tools/g0-spike/`.

### Notes
- Acme `ACME_Web` payload (30,089 entities, 48,106 edges) ingests in about 3 s; tables about 48 MB.
- No client indexer yet (12.2) and no `code_*` MCP tools yet (12.3).

## [3.0.0] - 2026-11-23

Phase 11 (company brain, wave A) complete: teams and spaces, bot identities, connectors (folder, GitHub, Drive,
Gmail label-only), governance, company Q&A and client records.

### Added (Phase 11.6)
- Company Q&A: one question across every space you may read (`/ask`, `GET /api/ask?q=`, MCP `company_ask`).
  Answers are extractive and cited (`[n]` → space, memory id, connector file); when retrieval is not confident the
  answer is "I don't know" (weak leads listed separately, never as an answer). Drafts are never used; bots only
  see their own spaces.
- Client records for client spaces, Acme first (`/clients`, `/clients/{space}`, `GET /api/clients[/{space}]`,
  MCP `client_record`): status, industry, services, account owner, dates, tags, notes, plus facts computed from
  confirmed memories (counts by category, recent decisions/rules with ids, pending drafts, connectors).
  Readers of the space can view; admins and the space's Project admin edit; bots read only.
- Space export includes the client record.

### Fixed (found by the first folder sync)
- Connector privacy: each final chunk (with its title prefix) is checked for secrets again and PII-redacted again;
  file names / URLs are PII-redacted before storage; a path that itself contains PII is stored as a stable hash.
- NUL bytes from some PDFs/docx are stripped (they caused chunk-level `DataError`s).

### Changed
- Migration `0008_clients` (additive).
- Load test: 30 concurrent bots on dev (search, ask, saves, cross-space probes); see docs/operations.md.

### Security
- App image upgrades the bundled pip (>= 26.2) and setuptools (>= 84.1.0) in both the venv and the base Python,
  clearing the 9 fixable Trivy findings (incl. HIGH CVE-2025-47273). Remaining findings are Debian 12 base
  packages without upstream fixes yet.

### Why 3.0.0
- New top-level areas (Ask, Clients, Governance, Connectors) and two new MCP tools; no breaking API change.

## Earlier versions

Versions before 3.0.0 were developed privately (company-brain wave A: teams and spaces, bots, connectors, governance; RBAC and first-run bootstrap; search honesty and weekly eval; claims, conflicts and eval lab) and are not itemised here.
