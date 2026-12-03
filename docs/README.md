# CentralBrain documentation

Persistent long-term **project memory** for Cursor and humans:

- **MCP** over Streamable HTTP (`/mcp`)
- **Bootstrap 5** web UI (SB Admin 2–style sidebar layout) with multi-user auth
- **PostgreSQL** with `tsvector` FTS **+ pgvector** semantic search (hybrid default)
- **Local embeddings** (fastembed / ONNX — no cloud embedding APIs)
- **Analyze & drafts** — propose save/update/replace; confirm before live write
- **Conversation ingest** — paste a chat excerpt to extract durable facts into drafts
- **Cognitive** — memory graph, freshness/conflicts, ask questions from stored memories only
- **Search Engine** — RAG answers from Memories + Modules with citations; Q&A logged to `search_engine_logs`
- **Learning** — review usage signals and approve ranking tweaks (never rewrites memory text)
- **Admin analytics** — search access logs + LLM token usage on `/admin/search-stats` (super_admin)
- **Docker Compose** project `centralbrain` (app, Postgres 16 + pgvector, Redis, pgAdmin, backup; optional Ollama and Cloudflare Tunnel)

| Document | Description |
|----------|-------------|
| [**User guide**](user-guide.md) | Store and use memories — UI + Cursor (start here for daily use) |
| [Getting started](getting-started.md) | Install (Docker or native), first login, create a user, connect Cursor |
| [Architecture](architecture.md) | Components, hybrid retrieval, design choices |
| [Authentication & access](authentication.md) | Tokens, roles, project assignment |
| [Web UI](web-ui.md) | Screens, routes, CRUD flows |
| [MCP tools](mcp-tools.md) | Tool reference and Cursor examples |
| [HTTP JSON API](api.md) | REST-style endpoints used by the UI |
| [Data model](data-model.md) | Tables, enums, FTS + embeddings, migrations |
| [Configuration](configuration.md) | Environment variables and paths |
| [Operations](operations.md) | Start, stop, backup, restore, reindex, rotate tokens, upgrade, tunnel |
| [Acme examples](examples-acme.md) | End-to-end examples for project `Acme` |
| [People directory](people.md) | Roles, teams, projects and expertise |
| [Decision log](decisions.md) | Decisions, status, supersedes links and citations |
| [Meetings](meetings.md) | Meeting notes and transcripts; extracted decisions and action items |
| [Playbooks](playbooks.md) | Versioned step-by-step SOPs per space |
| [Notifications](notifications.md) | In-app notification center |
| [Analytics](analytics.md) | Org-admin usage dashboard (aggregates only) |
| [Single sign-on](sso.md) | Optional OIDC SSO, off by default |
| [Releasing](releasing.md) | Versioning and image tags |
| [Code graph](code-graph.md) | Index a codebase (client indexer), what leaves the PC, removing a code map |
| [Changelog](../CHANGELOG.md) | Version history |
| [Agent notes](../AGENTS.md) | How Cursor agents should use memory tools |

## Quick links

- UI (local): `http://127.0.0.1:8765/login`
- MCP (local): `http://127.0.0.1:8765/mcp`
- UI / MCP behind your own tunnel or proxy: `https://memory.example.com` / `https://memory.example.com/mcp`
- pgAdmin: `http://127.0.0.1:5050`
- Database: PostgreSQL + pgvector via `CENTRALBRAIN_DATABASE_URL` (Compose image `pgvector/pgvector:pg16`)
- Admin token (Compose host): `data/admin.token` (gitignored)
- Dev overlay: `docker-compose.dev.yml` (project `centralbrain-dev`, ports 8766 / 5051, `./data-dev`)
