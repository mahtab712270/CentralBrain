# Web UI

Bootstrap 5.3 (CDN) with an **SB Admin 2–style** layout (sidebar + topbar). Custom CSS/JS served from `/static`. Server-rendered HTML with `{{placeholder}}` templates (no Jinja).

## Login

- Path: `/login`
- **No sidebar/topbar** before authentication (auth layout)
- Paste bearer token → cookie session
- Logout: `/logout` clears cookie

## Layout (after login)

Indigo gradient **sidebar** (collapsible) + white **topbar** (user + logout). Content in `#content-wrapper` / `.container-fluid`.

The UI is **role-aware** (2.3.0). Menus and buttons follow the strict RBAC
matrix in both shadow and enforce mode; the server stays authoritative.

| Sidebar group | Links | Who |
|---------------|-------|-----|
| Core | Memories, Modules, Projects, Search | all signed-in users |
| Create / review | New, Analyze, Drafts, Conversation | Editor or Project admin on at least one project (Viewers see Review → Drafts) |
| Intelligence | Search Engine, Cognitive, Learning, Eval lab | all signed-in users |
| Project admin | My projects, Project audit, Project stats | Members who are Project admin somewhere |
| Admin | Users, Tokens, Memberships, Roles & permissions, Search stats, Audit log | Owner, Admin |
| Operations | Reprocess | Owner |

Topbar: name + role badge (links to `/account`), RBAC mode badge for admins.
Bots (`service`) cannot sign in to the web UI.

Static assets: `/static/css/sb-admin-2.css`, `/static/js/sb-admin-2.js` (Font Awesome + Nunito via CDN).

## Memories

| Path | Method | Purpose |
|------|--------|---------|
| `/memories` | GET | Index shell — project/status filters + jQuery DataTables (server-side) |
| `/api/memories/datatable` | GET | DataTables SSP JSON (`draw`, `start`, `length`, `search[value]`, `order`) |
| `/memories/new` | GET/POST | Create |
| `/memories/analyze` | GET/POST | Analyze candidate; optional commit |
| `/memories/drafts` | GET | Draft review queue |
| `/memories/conversation` | GET | Paste chat excerpts to extract facts; monitor + ingest |
| `/memories/{id}` | GET | Show — claim & evidence, open conflicts, history, supersede + delete |
| `/memories/{id}/edit` | GET | Edit form |
| `/memories/{id}/update` | POST | Save edits (claim fields + change reason → version row) |
| `/memories/{id}/supersede` | POST | Mark old superseded (with reason), create replacement |
| `/memories/{id}/verify` | POST | Record verification status + optional evidence |
| `/memories/{id}/conflicts/{link_id}/resolve` | POST | Resolve an open conflict: keep newer / keep older / scope split / dismiss |
| `/memories/{id}/auto-claims` | POST | **Auto-fill**: run llm_enrich / embeddings / conflicts / quality for this memory now and report each outcome |
| `/memories/{id}/auto-claims/status` | GET | `{"pending": bool}` while an automatic run is queued or running |
| `/memories/{id}/delete` | POST | Hard delete |

Fields: project, category, importance (1–5), source, status, content, plus the 2.0 claim fieldset (scope, stability, valid until, add evidence; edit also takes a change reason).  
The show page adds **Claim & evidence** (verification, stability, scope, validity, evidence list, verify form, **Auto-fill** button; shows "Auto-analysing claim…" and reloads when an automatic run for an unchecked memory finishes — see [operations.md](operations.md#automatic-claim-enrichment)), **Open conflicts** (only when the conflict engine opened links; nothing is superseded until you choose), and **History** (supersession chain + `memory_versions` rows).  
List/show also display **embedding status** (ready / pending / failed) and model metadata — never the raw vector.

The memories index loads rows via Ajax (page size 25 by default; 10 / 25 / 50 / 100). Filters stay above the table and are sent on every request; Filter reloads the table without a full page submit.

## Modules

Reusable feature packs (metadata + file tree) for copying into another project.

| Path | Method | Purpose |
|------|--------|---------|
| `/modules` | GET | Index shell — project/category/status filters + jQuery DataTables (server-side) |
| `/api/modules/datatable` | GET | DataTables SSP JSON (`draw`, `start`, `length`, `search[value]`, `order`) |
| `/modules/new` | GET/POST | Create module metadata |
| `/modules/{id}` | GET | Show — files list, ZIP download, delete |
| `/modules/{id}/edit` | GET | Edit metadata |
| `/modules/{id}/update` | POST | Save metadata |
| `/modules/{id}/delete` | POST | Hard delete module + files |
| `/modules/{id}/export` | GET | Download ZIP (paths preserved + `MODULE.md`) |
| `/modules/{id}/files/new` | GET/POST | Add file |
| `/modules/{id}/files/{file_id}/edit` | GET | Edit file |
| `/modules/{id}/files/{file_id}/update` | POST | Save file |
| `/modules/{id}/files/{file_id}/delete` | POST | Delete file |
| `/modules/{id}/files/{file_id}/download` | GET | Download one file (`Content-Disposition: attachment`) |
| `/api/modules/{id}/files/{file_id}` | GET | JSON `{ file }` for the Details modal (ACL enforced) |

On the module show page, each file row has **Details** (Bootstrap modal via AJAX, no navigation), **Download**, **Edit**, and **Delete**.

Fields: project, slug, title, description, category, stack, version, incorporate_notes, status.  
Files: relative path, kind (`code`/`ui`/`docs`/`config`/`test`), content.

Same DataTables SSP pattern as memories (page size 25; filters via Ajax `data`).

## Projects

| Path | Method | Purpose |
|------|--------|---------|
| `/projects` | GET | Index — assigned projects (all for admin) |
| `/projects/new` | GET/POST | Create (admin) |
| `/projects/{id}` | GET | View; admin can edit |
| `/projects/{id}/update` | POST | Update name/description/notes (admin) |
| `/projects/{id}/delete` | POST | Delete if no memories reference it (admin) |
| `/projects/{id}/assign-user` | POST | Assign a user to this project (admin) |

Rename updates `memories.project` and `user_projects.project`.

**Reprocess (super_admin):** each project row has **Reprocess**; the header has **Reprocess all projects**. The modal selects steps (backfill / embeddings / conflicts default; llm_enrich with token-cost warning; quality) and dry run; progress polls `GET /api/admin/reprocess/{id}` every 2 s, with a job history table. See [operations.md](operations.md#reprocess-existing-data-20).

## Code (3.4.0)

- **/code**: spaces with indexed code, and a search box across every space you may read.
- **/code/{space}**: sources (entities, edges, stale links, last runs), search, the **Endpoints** table (route,
  verbs, `[Authorize]`, filter attributes; filter by route, auth and filter name), **Needs review** (memories whose
  linked code changed or was removed) and the most connected entities.
- **/code/entity/C-123**: kind, path:line, signature, outgoing / incoming edges, **Impact** (what depends on it and
  which endpoints are affected), linked memories, and a form to link a memory (needs write on the memory's space;
  linking again re-verifies a stale link).

Only spaces you may read are shown; an entity in another space shows "not found".

## Eval lab

`/eval?project=` — golden questions (expected memory ids or "expect I don't know"), **Run eval** (rrf / legacy / both) and a runs table with recall@5/10, precision@5, MRR, citation coverage, IDK accuracy, p95 latency and health rates. Routes: `POST /eval/questions`, `POST /eval/questions/{id}/delete`, `POST /eval/run`. Project ACL applies.

## Account and admin screens (2.3.0)

| Path | Method | Who | Purpose |
|------|--------|-----|---------|
| `/account` | GET | all | My role, project roles, token status and expiry |
| `/account/token` | POST | Owner, Admin, Member | Rotate my token (shown once, no-store, cookie refreshed) |
| `/my/projects` | GET | all | My projects and role; Project admins get audit/stats links |
| `/admin/tokens` | GET | Owner, Admin | Token state, expiry, rotation; rotate, revoke, set expiry |
| `/users/{id}/expiry` | POST | Owner, Admin | `days` = 7–365 or `never` (bots ≤ 90, never "never") |
| `/admin/memberships` | GET | Owner, Admin | Users × projects role grid |
| `/admin/roles` | GET | Owner, Admin | Roles, permission matrix, RBAC mode, shadow denials |

## Users (super_admin)

| Path | Method | Purpose |
|------|--------|---------|
| `/users` | GET | Index |
| `/users/new` | GET/POST | Create + show token once |
| `/users/{id}` | GET | Profile + projects + actions |
| `/users/{id}/update` | POST | Save display_name, email, notes |
| `/users/{id}/assign` | POST | Assign project by name |
| `/users/{id}/unassign` | POST | Unassign project |
| `/users/{id}/regen` | POST | New token (shown once) |
| `/users/{id}/status` | POST | Enable / disable |

## Search

- `/search?q=...&type=memories|modules&mode=hybrid|keyword|semantic&project=&category=`
- **Memories:** hybrid retrieval by default (Postgres FTS + local pgvector), scoped by assignment; each hit has a **Why this memory?** disclosure (ranker, ranks, similarity, multipliers, reasons, conflict note)
- **Modules:** Postgres FTS over metadata + file content, scoped by assignment
- Memory searches (MCP / UI / API) are fail-open logged to `memory_search_logs` for super-admin analytics; module search is not logged
- Secret-looking queries are stored as `[redacted]`
- Mode applies to memories only; modules always use FTS

## Analyze & drafts

Submit a fact candidate; the system proposes save / update / replace into a **draft**. Confirm on Drafts before it becomes live memory.

| Path | Method | Purpose |
|------|--------|---------|
| `/memories/analyze` | GET/POST | Propose candidate → pending **draft** (LLM when enabled) |
| `/memories/drafts` | GET | Review proposed memory changes; confirm or reject |
| `/memories/drafts/{id}` | GET | Review draft; Confirm / Reject |
| `/memories/drafts/{id}/confirm` | POST | Write live memory from draft |
| `/memories/drafts/{id}/reject` | POST | Discard draft |

### Conversation

Paste a short coding chat excerpt to pull out durable facts. Strong new facts may save automatically; updates and replacements wait in Drafts for your review.

| Path | Methods | Purpose |
|------|---------|---------|
| `/memories/conversation` | GET | Monitor flag, mode, limits, pending drafts, last result |
| `/memories/conversation/extract` | POST | Extract candidates only |
| `/memories/conversation/ingest` | POST | Ingest → drafts |

Sidebar: **Analyze**, **Drafts**, **Conversation**, **Search Engine**, **Cognitive**, **Learning**. Confirm is required before live memory write (except strong auto-saved new facts).

## Search Engine

Full RAG over **Memories and Modules** (separate from hit-list `/search` and memory-only Cognitive Reason). Every Q&A is stored in `search_engine_logs`.

| Path | Method | Purpose |
|------|--------|---------|
| `/search-engine` | GET | Ask form (AJAX); recent logged Q&A for `?project=` |
| `/api/search-engine` | POST | JSON `{ "project", "question", "source"?: "ui"\|"api", "include_history"?: true }` → answer + Memory/Module citations; optional `history` |
| `/api/search-engine/history` | GET | JSON `{ project, logs }` for recent Q&A (`?project=` required for rows; `?limit=` optional) |
| `/api/search-engine/memory/{id}` | GET | JSON `{ memory }` for the memory info modal (ACL enforced) |
| `/api/search-engine/logs/{id}` | GET | Hydrate a saved Q&A into a Latest-result payload (no new RAG run) |
| `/api/search-engine/brain` | GET | Scoped Memory brain graph for cited IDs (`?project=&ids=1,2&expand=1`) → `{ nodes, edges, metadata }` |

The page submits via `fetch` to `/api/search-engine` and updates the result cards and history table **without a full reload**. After each answer (live search or history hydrate), **Answer flow** (Mermaid: question → cited Memories/Modules → answer) and **Linked Memory brain** (vis-network of supporting memories + 1-hop links via `/api/search-engine/brain`) render below the result. Navigational links on this page (memory/module refs, modal “Open full page”, flowchart/brain node opens) use a new browser tab (`target="_blank"` / `window.open`). Click a **Recent Q&A** row to reload that saved answer into Latest result (loader + refs + visuals; does not re-run Search Engine). Memory reference cards include an info icon that opens a Bootstrap modal and loads full memory details via AJAX. Does not mutate memories or modules. Distinct from `/search` (ranked hit lists) and `/cognitive` Reason (memories only).

## Cognitive

See how memories connect for a project, check freshness and conflicts, and ask a question answered only from stored memories (does not change any memory).

| Path | Method | Purpose |
|------|--------|---------|
| `/cognitive` | GET | Project dashboard: stat cards, Chart.js charts, **Memory brain** (vis-network graph by category), ask-a-question form |
| `/cognitive/reason` | POST | Answer from stored memories only; result as cards (raw JSON in `<details>`) |
| `/api/cognitive/graph` | GET | JSON `{ nodes, edges, metadata }` for the graph (`?project=` required; optional `limit`) |

Query `?project=` loads charts. Query `?focus={memory_id}` highlights that node after load. Memory detail has **Open in graph**. Raw stats JSON remains in a collapsed `<details>` block.

## Learning

Review how memories are used and approve ranking tweaks. Learning never changes memory text — you confirm every policy change.

| Path | Method | Purpose |
|------|--------|---------|
| `/learning` | GET | Stat cards (events, useful rates, proposal counts), Chart.js events-by-type bar, policies, pending approve/reject |
| `/learning/evaluate` | POST | On-demand learning evaluation |
| `/learning/proposals/{id}/approve` | POST | Approve proposal (never auto) |
| `/learning/proposals/{id}/reject` | POST | Reject proposal |

## Admin: Search stats

Super-admin only. Observability for **memory search access** and **LLM token usage**.

### What is logged

| Signal | Table | Sources | Notes |
|--------|-------|---------|-------|
| Memory searches | `memory_search_logs` | MCP `memory_search`, UI `/search` (memories), `/api/search` | Module search not logged; secret-looking queries → `[redacted]` |
| LLM chat completions | `memory_llm_usage_logs` | All paths through `post_chat_completion` | purpose / model / tokens / latency; **no raw prompts** |

Token counts come from the provider `usage` object when present; otherwise estimated as `≈ len(prompt+completion)/4` (`estimated=true`). Logging is fail-open and never breaks LLM or search paths.

### Routes

| Path | Method | Purpose |
|------|--------|---------|
| `/admin/search-stats` | GET | Dashboard: search + AI token summary cards, Chart.js (by day / mode / project / source), server-side DataTables for top queries / recent searches / recent AI calls (`?project=` optional, `?days=` 7/30/90) |
| `/api/admin/search-stats` | GET | JSON `{ stats, llm_usage }` for the same filters (summary only — no full row dump) |
| `/api/admin/top-queries/datatable` | GET | DataTables SSP: query, count, avg_hits, last_seen |
| `/api/admin/search-logs/datatable` | GET | DataTables SSP: recent search log rows |
| `/api/admin/llm-usage/datatable` | GET | DataTables SSP: purpose, model, tokens, latency, status |

Ajax tables pass `days` + `project` from the page filter (same as the Load form). Page length default 25; length capped at **100** per request. Non-admins receive **403**.

LLM purposes: `judge`, `extract`, `reason`, `rewrite`, `compress`, `curate`, `audit`, `link_suggest`, `module_plan`, `other`.


## Memory detail evaluation

`/memories/{id}` shows evaluation scores as a definition list plus Bootstrap progress bars (freshness / consistency / usage), stale/conflict badges, and a link to open the memory in the Cognitive graph.

## Legacy redirects

| Old | New |
|-----|-----|
| `/` | `/memories` |
| `/new` | `/memories/new` |
| `/memory/{id}` | `/memories/{id}` |
| `/admin` | `/users` |

## Flash messages

Success/error alerts via `?message=` and `?error=` query params after redirects.
