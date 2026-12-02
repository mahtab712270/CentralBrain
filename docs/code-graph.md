# Code graph (Phase 12)

CentralBrain can hold a **map of a codebase** per space: files, namespaces, classes, methods, controllers, HTTP
endpoints (route, verbs, auth, filters), EF contexts, tables and procedures, DI bindings, NuGet dependencies and
config *keys*, plus the edges between them. Bots and people use it to answer "where is X", "what calls Y",
"which endpoints touch table Z".

## What leaves your PC (privacy)

The indexer runs on your PC. It sends **structure only**:

| Sent | Never sent |
|---|---|
| names (class, method, property, endpoint, table, config key) | code bodies, comments, string literals |
| kind, file path, line number, short signature (parameter types) | config **values**, connection strings, secrets |
| edges (contains, calls, inherits, injects, uses, maps_to, exposes, ...) with confidence | `.cshtml`/`.razor` views (unless `--include-views`) |
| route templates, HTTP verbs, `[Authorize]`, filter attribute names | `bin/`, `obj/`, `packages/`, `*.Designer.cs`, `*.min.js` |
| package id + version from `.csproj` / `packages.config` | git history (git is never called) |

Twice-checked: the indexer whitelists fields, and the server refuses any `value`/`body`-like attribute, drops labels
that look like secrets and masks personal data in names and paths.

Graphify (Apache-2.0) is run as a subprocess with `PATH` = the indexer venv only, no cloud keys, `GRAPHIFY_BACKEND=none`
and a guard that blocks git and every network connection. It only sees a copy of your **code files**; config files
are read by our own key-only reader in place.

## Install (once, on the PC)

    python -m venv .venv-indexer
    .venv-indexer\Scripts\pip install -r requirements-indexer.txt

## Index a codebase

Dry run to a file (nothing uploaded):

    .venv-indexer\Scripts\python -m code_indexer index path\to\acme-web --space Acme --source acme-web --out acme.json

Upload (token with write on the space, read from a file and never printed):

    .venv-indexer\Scripts\python -m code_indexer index path\to\acme-web --space Acme --source acme-web ^
        --push http://127.0.0.1:8765 --token-file %USERPROFILE%\.centralbrain-token

Then, for changes only: add `--incremental` (uses the indexer's own SHA-256 manifest; first run is always full).
Run a full index now and then (for example weekly) to tidy edges that incremental runs cannot see.

Or ingest a payload file inside the server container (no token needed):

    docker cp acme.json centralbrain-app-1:/tmp/p.json
    docker exec centralbrain-app-1 python -m central_brain.code_graph.ingest_file /tmp/p.json --space Acme --source acme-web --actor admin
    docker exec -u root centralbrain-app-1 rm -f /tmp/p.json

Options: `--include-views`, `--exclude "<glob>"` (repeatable), `--work <dir>` (mirror, Graphify cache and manifest;
default `%LOCALAPPDATA%\centralbrain-indexer\<space>__<source>`).

## Using it

- **Ask / bots**: `code_search`, `code_entity_get`, `code_graph_query`, `code_impact` ("which endpoints touch table
  X?"), `code_endpoints`, `code_changes`. See [mcp-tools.md](mcp-tools.md). Entities are cited as `C-<id>`.
- **Pages**: `/code`, `/code/{space}`, `/code/entity/C-123` ([web-ui.md](web-ui.md)).
- **Company Q&A**: `/ask` also lists code the question names (from spaces you may read).

## Linking memories to code (and staleness)

Link a memory to the code it describes (`memory_code_link`, or the form on the entity page). Links stay inside one
space. When a later index modifies or removes a linked entity's file, the link is marked **stale** and the memory
appears under **Needs review** on `/code/{space}` (and `code_stale_links`). Review the memory, then link again to
re-verify (or unlink). Memories are never edited or verified automatically; `code_link_suggest` only proposes.

## Removing a code map

Code maps are soft-updated (removed items get `removed_at`). To delete one source completely:

    docker exec centralbrain-postgres-1 psql -U <db-user> -d <db-name> -c "DELETE FROM code_sources WHERE project = 'Acme' AND name = 'acme-web'"

This cascades to its entities, edges, runs, communities, file changes and memory links. Memories are not touched.

## Path lookup and graph view (3.10.0)

Find a shortest path between two entities in the same space (undirected over `code_edges`, default
at most 6 hops). Names can be a `C-<id>`, a qualified name, or a fuzzy name; if several entities
share the name, the API returns candidates to pick from.

- MCP: `code_path`
- HTTP: `GET /api/code/path?project=Acme&from=AccountController&to=tbl_customer`
- UI: open `/code/Acme/path` (or `/code/{space}/path?from=...&to=...`). Each entity page also
  shows a 1–2 hop neighborhood graph (capped at 80 nodes). Click a node to open its page.
- The graph uses the vendored vis-network script under `/static/js/vendor/`; no CDN.
