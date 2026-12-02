# HTTP JSON API

Used by the web UI and available for scripts. Same auth as MCP: Bearer header or login cookie.

Base: `http://127.0.0.1:8765` (or `https://memory.example.com`)

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Public liveness `{"status":"ok"}` |
| GET | `/api/context?project=` | Active context memories + `context_text` |
| GET | `/api/search?q=&project=&category=&limit=&mode=` | Hybrid / keyword / semantic search (`mode` default `hybrid`) |
| POST | `/api/search-engine` | Search Engine RAG: `{ project, question, source?, include_history? }` → answer + Memory/Module citations; logs Q&A |
| GET | `/api/search-engine/history` | Recent Search Engine Q&A logs (`?project=&limit=`) |
| GET | `/api/search-engine/memory/{id}` | Single memory for Search Engine info modal |
| GET | `/api/search-engine/logs/{id}` | Hydrate saved Q&A into Latest-result shape (no re-RAG) |
| GET | `/api/search-engine/brain` | Scoped Memory brain for Search Engine citations (`?project=&ids=1,2,3&expand=1`) → `{ project, nodes, edges, metadata }` |
| POST | `/api/save` | JSON body → create memory (indexes embedding when possible); 3.7.0 firewall: 422 reject, 202 draft |
| POST | `/api/firewall/check` | 3.7.0: dry-run the Memory Firewall on a candidate (saves nothing) |
| GET/POST | `/api/tasks` | 3.8.0: list your tasks / start one `{kind, project, params}` (202 + handle) |
| GET | `/api/tasks/{id}` | 3.8.0: task status, progress, result |
| POST | `/api/tasks/{id}/cancel` | 3.8.0: request cancel |
| GET | `/api/ask?q=` | 3.0.0: one question across every space you may read → `{status: answered\|dont_know, answer, sources[{n, memory_id, space, category, from}], leads, spaces_searched}` |
| GET | `/api/clients` | 3.0.0: client spaces you may read with their record status |
| GET | `/api/clients/{space}` | 3.0.0: client record + facts computed from memory |
| POST | `/api/code-graph/{space}/ingest?source=` | 3.1.0: ingest a code-graph payload (structure only; write on the space; gzip accepted from 3.2.0) |
| GET | `/api/code-graph/{space}/status` | 3.1.0: code sources, counts by kind, stale links, last runs |
| GET | `/api/code-graph/search?q=&kinds=&limit=` | 3.3.0: search code in every space you may read |
| GET | `/api/code-graph/{space}/search?q=` | 3.3.0: search code in one space |
| GET | `/api/code-graph/entity/{C-id}` | 3.3.0: entity + edges by kind (404 if not in a space you may read) |
| GET | `/api/code-graph/entity/{C-id}/neighbors?direction=&edge_kinds=&depth=` | 3.3.0: neighbours, depth ≤ 2 |
| GET | `/api/code-graph/entity/{C-id}/impact?depth=` | 3.3.0: what depends on it, plus affected endpoints |
| GET | `/api/code-graph/{space}/changes` | 3.3.0: recent runs and file changes |
| GET | `/api/code-graph/{space}/communities` | 3.3.0: code clusters |
| GET | `/api/code-graph/{space}/god-nodes` | 3.3.0: most connected entities |
| GET | `/api/code-graph/{space}/endpoints?q=&authorize=&filter=&verb=` | 3.3.0: HTTP endpoints table |
| GET | `/api/code-graph/{space}/stale-links` | 3.4.0: memories whose linked code changed ("needs review") |
| GET | `/api/memories/{id}/code-links` | 3.4.0: code entities linked to a memory |
| POST | `/api/memories/{id}/code-links` | 3.4.0: `{"entity": "C-123", "relation": "mentions"}`; write on the memory's space; 201 |
| DELETE | `/api/memories/{id}/code-links/{C-id}?relation=` | 3.4.0: remove a link |
| GET | `/api/memories/{id}/code-suggestions` | 3.4.0: proposed links (nothing is linked automatically) |
| GET | `/code`, `/code/{space}`, `/code/entity/{C-id}` | 3.4.0: Code pages (HTML) |
| POST | `/api/memory/analyze` | Candidate JSON → decision (+ draft via propose) |
| POST | `/api/memory/extract` | Conversation → candidates (no writes) |
| POST | `/api/memory/ingest` | Conversation → LangGraph → drafts |
| POST | `/api/memory/commit` | Candidate + `action` → write when SAVE/UPDATE/SUPERSEDE |
| PATCH | `/api/memory/{id}` | Update fields |
| POST | `/api/memory/{id}/supersede` | `{ "replacement_content": "..." }` |
| DELETE | `/api/memory/{id}` | Hard delete |
| GET | `/api/modules?project=&category=&status=` | List module summaries |
| POST | `/api/modules` | Create module metadata |
| GET | `/api/modules/{id}` | Module + all files |
| PATCH | `/api/modules/{id}` | Update metadata |
| DELETE | `/api/modules/{id}` | Hard delete |
| GET | `/api/modules/{id}/export` | Same as GET (JSON tree) |
| POST | `/api/modules/{id}/files` | Add or replace file by path |
| GET | `/api/modules/{id}/files/{file_id}` | Single file JSON `{ file }` (for UI Details modal) |
| DELETE | `/api/modules/{id}/files/{file_id}` | Delete file |
| GET | `/api/memories/datatable` | DataTables SSP for memories index (auth user) |
| GET | `/api/modules/datatable` | DataTables SSP for modules index (auth user) |
| GET | `/api/admin/search-stats` | Super_admin: search + LLM usage summary (`?days=&project=`) → `{ stats, llm_usage }` |
| GET | `/api/admin/top-queries/datatable` | Super_admin: DataTables SSP for top queries |
| GET | `/api/admin/search-logs/datatable` | Super_admin: DataTables SSP for recent searches |
| GET | `/api/admin/llm-usage/datatable` | Super_admin: DataTables SSP for recent AI token usage |
| POST | `/api/admin/reprocess` | Super_admin: start 2.0 reprocess job `{project: "" \| "<name>", steps: [...], dry_run}` → 202 `{ job }`; 409 if a job already covers the project |
| GET | `/api/admin/reprocess` | Super_admin: recent jobs `{ jobs, steps, default_steps }` (`?project=&limit=`) |
| GET | `/api/admin/reprocess/{id}` | Super_admin: job status / progress / per-step summary |
| POST | `/api/admin/reprocess/{id}/cancel` | Super_admin: cancel (queued → cancelled; running → stops at next batch) |
| POST | `/api/admin/reprocess/{id}/resume` | Super_admin: resume a failed / interrupted job from its cursor |

Search `mode` values: `hybrid` (default), `keyword`, `semantic`.

Memory JSON includes embedding metadata (`embedding_status`, `embedding_model`, `embedding_version`, `embedding_content_hash`) but **never** the raw vector.

Admin DataTables endpoints accept the usual DataTables params (`draw`, `start`, `length`, `search[value]`, `order`) plus `days` and `project`. `length` is capped at 100. Non-admins get **403**.

## Auth

```http
Authorization: Bearer <token>
```

Unauthenticated → `401 {"error":"Unauthorized"}`  
Forbidden project → `403 {"error":"Forbidden: project not assigned"}`  
Validation → `400 {"error":"..."}`  
Missing memory → `404`

## Example: save

```http
POST /api/save
Authorization: Bearer …
Content-Type: application/json

{
  "project": "Acme",
  "category": "architecture",
  "content": "Acme ERP uses layered services with SQL Server.",
  "importance": 5,
  "source": "developer_confirmed"
}
```

Response `201` with the memory object (id, timestamps, confidence, status, embedding_status, …).

## Example: context

```http
GET /api/context?project=Acme
Authorization: Bearer …
```

```json
{
  "memories": [ { "id": 1, "project": "Acme", "...": "..." } ],
  "context_text": "Project: Acme\n\nArchitecture:\n- …\n"
}
```

## Example: hybrid search

```http
GET /api/search?q=order%20transaction%20deadlock&project=Acme&mode=hybrid&limit=10
Authorization: Bearer …
```

```json
{
  "memories": [ { "id": 12, "project": "Acme", "...": "..." } ],
  "mode": "hybrid"
}
```

## Example: create module + file

```http
POST /api/modules
Authorization: Bearer …
Content-Type: application/json

{
  "project": "Acme",
  "slug": "jwt-auth",
  "title": "JWT Auth",
  "category": "auth",
  "stack": "csharp",
  "incorporate_notes": "Register JwtService in DI; add middleware."
}
```

```http
POST /api/modules/1/files
Authorization: Bearer …
Content-Type: application/json

{
  "path": "src/Auth/JwtService.cs",
  "kind": "code",
  "content": "public class JwtService { }"
}
```

HTML CRUD routes are documented in [web-ui.md](web-ui.md). ZIP download: `GET /modules/{id}/export`.
