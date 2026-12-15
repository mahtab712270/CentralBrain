# CentralBrain

<p align="center">
  <img src="docs/centralbrain-banner.png" alt="CentralBrain: the self-hosted company brain for humans and AI agents" width="100%">
</p>

<p align="center">
  <b>A self-hosted company brain for people and AI coding agents.</b><br>
  Memories are short, evidence-backed facts. Answers come with citations, and the system says "I don't know" instead of guessing.
</p>

<p align="center">
  <a href="#quick-start-docker"><b>Quick start</b></a> ·
  <a href="docs/README.md"><b>Docs</b></a> ·
  <a href="docs/mcp-tools.md"><b>MCP tools</b></a> ·
  <a href="#tests">Tests</a> ·
  <a href="CHANGELOG.md">Changelog</a> ·
  <a href="CONTRIBUTING.md">Contributing</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-4.6.0-7F77DD" alt="Version 4.6.0">
  <img src="https://img.shields.io/badge/python-3.12-3776AB" alt="Python 3.12">
  <img src="https://img.shields.io/badge/postgres-16%20%2B%20pgvector-336791" alt="PostgreSQL 16 + pgvector">
  <img src="https://img.shields.io/badge/docker-compose-2496ED" alt="Docker Compose">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-6A62C9" alt="MIT license"></a>
</p>

<table>
  <tr>
    <td width="33%" valign="top">
      <b>Stays on your infrastructure</b><br>
      Run it with Docker Compose. Embeddings are local (fastembed). Memory text is never sent to a cloud embedding API. Ollama is optional.
    </td>
    <td width="33%" valign="top">
      <b>For people and agents</b><br>
      MCP server over Streamable HTTP (<code>/mcp</code>) works with Cursor and any MCP client, alongside a Bootstrap 5 web UI and a JSON API. Multi-user, project-scoped, with RBAC.
    </td>
    <td width="33%" valign="top">
      <b>Cited, or "I don't know"</b><br>
      A person reviews drafts before anything becomes durable. Answers use only memories you may read, with sources. Search quality is checked with golden-question eval and abstention thresholds.
    </td>
  </tr>
</table>

Version **4.6.0**. License: [MIT](LICENSE) (copyright (c) 2026 Mahtab). Third-party notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). See also [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## Features

- **MCP server** over Streamable HTTP (`/mcp`) plus a Bootstrap 5 web UI and a JSON API (multi-user, project-scoped)
- **PostgreSQL** with `tsvector` full-text search and **pgvector** hybrid search; local embeddings (fastembed), no cloud embedding APIs
- **Drafts and review:** propose, analyze and ingest; a person confirms before durable writes. Learning tweaks are approve-gated
- **Spaces, teams, bots and RBAC:** per-project isolation, role-based access, bot identities with rate limits
- **Connectors (read-only):** folder, GitHub, Google Drive, Gmail (label only), with secret and PII filtering
- **Company Q&A and client records:** one question across every space you may read, with citations
- **Code graph:** index a codebase on your own machine (structure only, no code bodies), then ask "where is X / what calls Y", with path lookup and a graph view
- **People directory:** roles, teams, projects and who knows what
- **Decision log:** first-class decisions with rationale, status, supersedes links and citations; `company_ask` cites accepted decisions
- **Meeting ingest:** paste or upload notes and transcripts (txt, md, vtt, docx); decisions and action items become drafts a person confirms
- **SOP playbooks:** versioned step-by-step procedures per space (draft, publish, retire), cited by `company_ask`
- **In-app notifications:** drafts to review, stale code links, due action items and eval regressions (nothing is emailed or posted)
- **Admin analytics:** question volume, "I don't know" rate, usage by space, person and day (aggregates only, no question text)
- **Optional OIDC single sign-on** for the web UI: **off by default**, only enabled with explicit `CENTRALBRAIN_SSO_*` settings; API and MCP stay bearer-token
- **Search quality tooling:** golden-question eval, weekly regression alert, abstention thresholds
- **Docker-first:** one Compose project (app, Postgres 16 + pgvector, Redis, pgAdmin, backup); optional Ollama and Cloudflare Tunnel



## See it in action

<p align="center">
  <img src="docs/media/cognitive-graph.gif" alt="Cognitive page: the memory graph beside the CentralBrain sidebar" width="820">
</p>

## Screenshots

<table>
  <tr>
    <td width="50%"><img src="docs/media/page-ask.png" alt="Ask page: question box, answers cite memories or say I don't know"></td>
    <td width="50%"><img src="docs/media/page-search.png" alt="Search page with keyword, semantic and hybrid modes"></td>
  </tr>
  <tr>
    <td align="center"><sub>Ask across the spaces you may read. Answers come with sources, or the system says "I don't know".</sub></td>
    <td align="center"><sub>Search active memories (keyword, semantic or hybrid) or modules.</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/media/page-login.png" alt="CentralBrain sign-in with a bearer token"></td>
    <td width="50%"><img src="docs/media/page-cognitive.png" alt="Cognitive page with the app sidebar and a memory graph"></td>
  </tr>
  <tr>
    <td align="center"><sub>Sign in with a bearer token</sub></td>
    <td align="center"><sub>Cognitive view of how memories relate</sub></td>
  </tr>
</table>

## Quick start (Docker)

Docker is the supported runtime. You need Docker with Compose v2.

```bash
git clone <your-fork-or-this-repo-url> centralbrain
cd centralbrain
cp .env.example .env        # PowerShell: Copy-Item .env.example .env
# Edit .env: set POSTGRES_PASSWORD, REDIS_PASSWORD and PGADMIN_DEFAULT_PASSWORD to long random values.
docker compose up -d
```

Compose refuses to start until those three passwords are set. The stack starts **app**, **postgres** (Postgres 16 + pgvector), **pgAdmin**, **Redis** and a **backup** job. Optional profiles: `--profile ollama`, `--profile tunnel` (alias `cloudflare`).

| Service | Reachability |
|---------|----------------|
| App (UI + `/mcp`) | http://127.0.0.1:8765 (override with `APP_HOST_PORT`) |
| Postgres 16 + pgvector | Internal only (`postgres:5432`); not published on the host |
| pgAdmin | http://127.0.0.1:5050 (override with `PGADMIN_HOST_PORT`), bound to 127.0.0.1 only |
| Redis | Internal only (`redis:6379`); the app falls back in-process if it is down |
| Backup | `pg_dump` on the Compose network into volume `centralbrain-pg-backups` |

The first start creates a **super_admin** and writes the admin token to `./data/admin.token` (gitignored). Then:

1. Open http://127.0.0.1:8765/login and paste the token.
2. Create users and projects in the UI.
3. Point your MCP client at this MCP server (see also root [`mcp.json`](mcp.json)):

```json
"centralbrain": {
  "url": "http://127.0.0.1:8765/mcp",
  "headers": { "Authorization": "Bearer PASTE_TOKEN" }
}
```

If a host tool needs SQL access, use `docker compose exec postgres psql -U <your-db-user> -d <your-db-name>` or the overlay `docker-compose.host-pg-port.yml` (publishes `127.0.0.1:5433` only).

The first boot of a **new** volume uses an empty database plus the app's startup schema. To restore a dump, mount it as described in [Operations](docs/operations.md). A single-container build for small installs is available:

```bash
docker build -f docker-allinone/Dockerfile -t centralbrain .
```

Embeddings default to **fastembed** (`nomic-ai/nomic-embed-text-v1.5`, 768 dimensions). **Ollama is optional**; the app starts without it. Memory text is never sent to cloud embedding APIs.

### Public hostname (Cloudflare Tunnel, optional)

Use the Compose service `cloudflared` (profile `tunnel` or `cloudflare`) and set `CLOUDFLARE_TUNNEL_TOKEN` in `.env` (never commit it). The service targets `http://app:8765` on the Compose network, and you point your own hostname (for example `memory.example.com`) at the tunnel. Set `CENTRALBRAIN_COOKIE_SECURE=1` when serving over HTTPS. Details: [Getting started](docs/getting-started.md) and [Operations](docs/operations.md).

## Quick start (native Python)

Native Python is for local experiments; Docker is the supported runtime. You need a PostgreSQL 16 instance with the `pgvector` extension (for example the Compose `postgres` service published with the host-port overlay):

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
export CENTRALBRAIN_DATABASE_URL="postgresql://USER:PASSWORD@127.0.0.1:5433/DBNAME"
python -m central_brain
```

The admin token is written to `~/.centralbrain/admin.token` on first start.

## Documentation

Full docs live in **[docs/](docs/README.md)**:

| Guide | Topic |
|-------|--------|
| [User guide](docs/user-guide.md) | Store and use memories (UI + MCP client) |
| [Getting started](docs/getting-started.md) | Install, login, MCP client setup |
| [Architecture](docs/architecture.md) | How the pieces fit |
| [Authentication](docs/authentication.md) | Tokens, roles, project access |
| [Web UI](docs/web-ui.md) | Screens and routes |
| [MCP tools](docs/mcp-tools.md) | Tool reference |
| [HTTP API](docs/api.md) | JSON endpoints |
| [Data model](docs/data-model.md) | Schema and enums |
| [Configuration](docs/configuration.md) | Environment variables and paths |
| [Operations](docs/operations.md) | Start, stop, backup, restore, reindex, rotate tokens, upgrade, tunnel |
| [Code graph](docs/code-graph.md) | Index a codebase and query it |
| [People directory](docs/people.md) | Roles, teams, expertise |
| [Decision log](docs/decisions.md) | Decisions, status and citations |
| [Meetings](docs/meetings.md) | Meeting notes ingest and extracted drafts |
| [Playbooks](docs/playbooks.md) | Versioned SOPs per space |
| [Notifications](docs/notifications.md) | In-app notification center |
| [Analytics](docs/analytics.md) | Admin usage dashboard |
| [Single sign-on](docs/sso.md) | Optional OIDC SSO (off by default) |
| [Examples](docs/examples-acme.md) | Sample MCP and UI flows for a fictional project, "Acme" |
| [Agent notes](AGENTS.md) | Guidance for AI coding agents using the MCP tools |
| [Releasing](docs/releasing.md) | Versioning and image tags |
| [Changelog](CHANGELOG.md) | Release notes |

## Tests

Use the disposable Postgres in `docker-compose.test.yml` (`127.0.0.1:55432`). Never point the tests at a production database. Fixtures do not read `.env` files.

```bash
docker compose -f docker-compose.test.yml up -d --wait
export CENTRALBRAIN_TEST_DATABASE_URL="postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_test"
pytest -q
docker compose -f docker-compose.test.yml down -v
```

(`centralbrain` / `change-me` are throwaway credentials for the disposable test container only.)

Full local quality gate (ruff, mypy, pytest, docker build, image scan): `scripts/check.sh` (Linux/macOS) or `powershell -File scripts\check.ps1` (Windows).

## Layout

```text
central_brain/       Application package
code_indexer/        Client-side code indexer (runs on your machine, uploads structure only)
migrations/          Alembic migrations
scripts/             Quality gate, image tags, backup, eval and reindex helpers
docker/              Bootstrap, backup and pgAdmin helpers for Compose
docker-allinone/     Single-container image
Dockerfile           Multi-stage app image (`python -m central_brain`, non-root)
docker-compose.yml   Compose project `centralbrain` (127.0.0.1:8765)
docker-compose.test.yml  Disposable test Postgres (127.0.0.1:55432 only)
.env.example         Environment template (copy to .env)
docs/                Documentation
tests/               Pytest suite
```

## Compatibility

For older installs:

- `python -m central_brain` starts the app.
- Configuration uses `CENTRALBRAIN_*` environment variables.
- The MCP endpoint is `/mcp`; tool names (`memory_*`, `module_*`, `search_engine`, ...) are stable.
- The login cookie name is `centralbrain_token`. Compose defaults `POSTGRES_USER` and `POSTGRES_DB` to `centralbrain`.

## Contributors

- [pranta khandaker](https://github.com/prantakhandaker) (`@prantakhandaker`)
