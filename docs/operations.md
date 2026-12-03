# Operations

Runbook for **CentralBrain** on the `centralbrain` Compose project. The app listens on [http://127.0.0.1:8765](http://127.0.0.1:8765). Docker is the supported runtime. Do not publish container Postgres on host port 5432 (it is often taken by a local install). Do not delete volumes, backups, or secrets. Do not rotate, expire, or revoke existing tokens unless you mean to.

Related: [releasing](releasing.md).

## Start

From the product tree:

```powershell
cd path\to\CentralBrain
docker compose -p centralbrain up -d
```

That starts **app**, **postgres** (Postgres 16 + pgvector, internal only), **pgAdmin**, **Redis**, and the **backup** job. Health:

```powershell
Invoke-RestMethod http://127.0.0.1:8765/live
Invoke-RestMethod http://127.0.0.1:8765/ready
```

`/live` (and `/health`) is liveness. `/ready` is readiness: Postgres is up and Alembic is at head. Redis down is reported but is not a readiness failure.

Optional profiles (to test the config without starting a tunnel, run `docker compose --profile tunnel config` with a dummy token):

```powershell
docker compose -p centralbrain --profile ollama up -d
docker compose -p centralbrain --profile tunnel up -d   # alias: --profile cloudflare
```

Development overlay (separate project, ports, and volumes; never attach it to a production stack):

```powershell
New-Item -ItemType Directory -Force .\data-dev | Out-Null
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

App: [http://127.0.0.1:8766](http://127.0.0.1:8766).

### pgAdmin

[http://127.0.0.1:5050](http://127.0.0.1:5050) (127.0.0.1 only; not on the tunnel). A pre-loaded **CentralBrain** server points at the Compose Postgres (`host=postgres`, port `5432` on the Compose network). Log in with `PGADMIN_DEFAULT_EMAIL` / `PGADMIN_DEFAULT_PASSWORD` from `.env`.

### First-boot time and healthchecks

With a warm Fastembed cache at `data/.fastembed`, the app typically becomes healthy in **8–15 seconds**. A cold first boot (model download, ~500 MB) can take **a few minutes**. Image and Compose `HEALTHCHECK` `start_period` is **180 seconds** so a cold start is not marked unhealthy. The Docker `HEALTHCHECK` probes `/health` (liveness), not `/ready`, so a brief Postgres blip does not flap the container.

### Single listener

Only one process should listen on `127.0.0.1:8765`. If Compose fails with “port is already allocated”, stop the other listener first. Do not start the all-in-one container on 8765 beside this stack.

## Stop

```powershell
cd path\to\CentralBrain
docker compose -p centralbrain stop app          # app only; database stays up
docker compose -p centralbrain stop              # all services in the project, volumes kept
```

Prefer `stop` over `down` on a production project. Never use `down -v` on `centralbrain`: that deletes the volumes (including `centralbrain_centralbrain-pgdata`).

## Backup

Use `pg_dump` **inside** the Compose network. Also keep a copy of `data/admin.token` (gitignored). Keep dated dumps under `data/` until you have verified a newer one.

### Automated Compose backup

The `backup` service writes daily custom-format dumps into volume `centralbrain_centralbrain-pg-backups` (`centralbrain-YYYYMMDD-HHMMSS.dmp`, keep last 7). Interval: `BACKUP_INTERVAL_SEC` (default 86400).

When `BACKUP_DATA_DIR` is set on that service (the dev overlay does this for `./data-dev`), the same loop also writes `centralbrain-data-YYYYMMDD-HHMMSS.tar.gz` of `/data`. Without it, use the host helpers below for a `/data` backup.

### One-off Postgres dump (Compose)

```powershell
cd path\to\CentralBrain
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
docker exec centralbrain-postgres-1 pg_dump -Fc --no-owner --no-acl -U <db-user> -d <db-name> -f /tmp/centralbrain-$stamp.dmp
docker cp "centralbrain-postgres-1:/tmp/centralbrain-$stamp.dmp" "data\backup-manual-$stamp.dmp"
docker exec centralbrain-postgres-1 rm -f /tmp/centralbrain-$stamp.dmp
```

Confirm the file starts with `PGDMP` and `pg_restore -l` lists `vector`, `projects`, `memories`, and `users`.

### `/data` backup (host)

```powershell
powershell -File scripts\backup-data.ps1 -Source .\data -Dest ".\backups\centralbrain-data-$stamp.tar.gz"
```

The helper is tested against a fixture directory (see `tests/test_phase6_backup_data.py`). On Linux: `scripts/backup-data.sh --source ./data --dest /path/to/archive.tar.gz`. Default examples in comments use `./data-dev` so a typo does not pack the production tree; passing `.\data` is deliberate when you want a `/data` archive.

### All-in-one container (small-install mode)

These commands talk to Postgres inside an all-in-one container named `centralbrain`. Do not start that container on port 8765 while the Compose app is running.

```powershell
docker exec centralbrain pg_dump -U <db-user> -d <db-name> -Fc -f /tmp/centralbrain.dump
docker cp centralbrain:/tmp/centralbrain.dump ".\backups\centralbrain-$stamp.dmp"
```

## Restore

Always rehearse a restore on a **throwaway database** first — the test instance on `127.0.0.1:55432` (`centralbrain-test-pg`) or a new volume. Never restore over the production `centralbrain_centralbrain-pgdata` volume outside a planned maintenance window.

### Rehearsal on the throwaway test Postgres

```powershell
# 1) Copy a container dump (or an existing data/backup-*.dmp) into the test container.
docker cp data\backup-manual-YYYYMMDD-HHMMSS.dmp centralbrain-test-pg:/tmp/rehearsal.dmp
docker exec -e PGPASSWORD=change-me centralbrain-test-pg `
  psql -U centralbrain -d postgres -c "CREATE DATABASE centralbrain_restore_rehearsal OWNER centralbrain;"
docker exec -e PGPASSWORD=change-me centralbrain-test-pg `
  pg_restore --username centralbrain --dbname centralbrain_restore_rehearsal --no-owner --no-acl --clean --if-exists /tmp/rehearsal.dmp
# 2) Verify counts and alembic_version, then drop the rehearsal database.
docker exec -e PGPASSWORD=change-me centralbrain-test-pg `
  psql -U centralbrain -d postgres -c "DROP DATABASE centralbrain_restore_rehearsal;"
```

Do not drop `centralbrain_test` (the pytest database) and do not use `docker compose -f docker-compose.test.yml down -v` unless you intend to throw away only the test volume.

### Planned restore into Compose Postgres (maintenance window only)

Stop the app first (`docker compose -p centralbrain stop app`), restore, run `python -m central_brain.db.migrate` (or start the app, which upgrades to head), then start the app again. Prefer restoring into a copy and failing over only once verified.

## Reindex embeddings

After changing `MEMORY_EMBEDDING_MODEL` / dimension / version, or to backfill failed rows. Resumable: skips rows already `ready` with a matching model/version/content hash unless `--force`.

```powershell
cd path\to\CentralBrain
docker compose -p centralbrain exec app python scripts/reindex_embeddings.py
docker compose -p centralbrain exec app python scripts/reindex_embeddings.py --force
```

Do this on a throwaway copy first if you are changing the model or dimension.

## Rotate tokens

Existing tokens keep working until you rotate, expire, or revoke them. The login cookie name is `centralbrain_token`.

- **View users:** Web UI **Users**, or `docker compose -p centralbrain exec postgres psql -U <db-user> -d <db-name>`.
- **Create a new user / token:** UI **Users** (super_admin). New tokens have `token_expires_at` NULL (never expire) unless you set an expiry.
- **Rotate one user's token:** UI, or the `regenerate_token` path in the database API. This issues a **new** secret, sets `token_rotated_at`, and clears `token_revoked_at`. The previous secret stops working. Have a plan to distribute the new token first.
- **Revoke** without issuing a new secret: sets `token_revoked_at`. The next request is rejected. Revoke deliberately.
- After any intentional rotation, update the matching `data/admin.token` file (and any MCP client config) in the **same** step so the file and the hash cannot drift.

## Upgrade

Recommended promotion path: develop and test on the dev overlay and the throwaway test database, then deploy to production. The safe production pattern is **app-only**:

1. Quality gate on the throwaway database (`scripts/check.ps1`). Rehearse Alembic on a **copy** of your data (test instance on 55432), not on production.
2. Fresh `pg_dump` into `data/`. Tag the running image (`centralbrain-app:pre-<change>`).
3. Build the new app image. Retag `:local` only when ready.
4. `docker compose -p centralbrain up -d --no-deps app` only. Postgres, Redis, pgAdmin, backup, and all volumes stay untouched.
5. Verify `/health`, `/live`, `/ready`, `/login`, record counts, embeddings, Alembic head, existing tokens, search, `/mcp`, `uid=1000`, and that sibling containers were not recreated.
6. On failure, retag the rollback image as `:local` and repeat `up -d --no-deps app`. If the new schema is not backward compatible, restore the pre-change dump or downgrade Alembic rehearsed on a copy first.

Schema changes go through Alembic. The app runs `python -m central_brain.db.migrate` at startup (`0001_baseline` stamp for unversioned databases, then `alembic upgrade head`). Host port 5432 is refused unless the process is in Docker (all-in-one) or `CENTRALBRAIN_ALLOW_LOCAL_5432` is set.

```powershell
docker compose -p centralbrain exec app python -m central_brain.db.migrate
docker compose -p centralbrain exec app alembic heads
```

## Tunnel

The optional `cloudflared` service (profiles `tunnel` or `cloudflare`) points at `http://app:8765` on the Compose network. The token comes from `CLOUDFLARE_TUNNEL_TOKEN` in `.env` (or a mounted secret). Never commit a real token.

```powershell
# Config validate only (dummy token, do not start the service):
$env:CLOUDFLARE_TUNNEL_TOKEN = "validate-only"
docker compose --profile tunnel config
# To run it (with a real token in .env):
docker compose -p centralbrain --profile tunnel up -d
```

Set `CENTRALBRAIN_COOKIE_SECURE=1` when the UI is served over HTTPS. MCP clients use `https://<hostname>/mcp` with `Authorization: Bearer <token>`. Point your own public hostname (for example `memory.example.com`) at the tunnel in the Cloudflare dashboard.

Service URL in the tunnel must be `http://app:8765` (Compose DNS), not `localhost`.

## First run and upgrades (2.1.0)

The one-shot `bootstrap` service runs before `app` (`depends_on: service_completed_successfully`). It uses the pg16 image and never touches host port 5432.

| Situation | What happens |
|-----------|--------------|
| Fresh volume, no `data/.centralbrain-install` | Blank migrated database and one super_admin. Token in `data/admin.token` (never printed) |
| Existing data, migration pending | Verified `pre-upgrade-<from>-to-<to>-<ts>.dmp` in the `centralbrain-pg-backups` volume (+ `.json` counts), then the app migrates. Keeps the newest 5 |
| Existing data at head | Nothing (normal restart) |
| Empty database + `CENTRALBRAIN_RESTORE_FROM=latest` (or a file name in the backups volume) | Restores the newest readable dump, then the app migrates. Never restores into a database that has any table |
| Empty database but the install marker exists | **Refuses to start** (bootstrap and app). Restore with `CENTRALBRAIN_RESTORE_FROM=latest`, or set `CENTRALBRAIN_ALLOW_BLANK_REINIT=1` for one start to begin blank on purpose |
| Tables but no CentralBrain schema | Refuses; review manually |

Production deploys keep the safe pattern and run the bootstrap explicitly:

```powershell
docker compose -p centralbrain run --rm --no-deps bootstrap
docker compose -p centralbrain up -d --no-deps app
```

## RBAC mode

`CENTRALBRAIN_RBAC_MODE` in `.env`: `shadow` (log-only) or `enforce`. Review would-be denials before enforcing:

```powershell
docker compose -p centralbrain exec app python -m central_brain.admin rbac mode
# Audit page (org admin): http://127.0.0.1:8765/audit?action=rbac.
```

Switch to enforce: set `CENTRALBRAIN_RBAC_MODE=enforce` in `.env`, then `docker compose -p centralbrain up -d --no-deps app`. Back to log-only: set `shadow` and run the same command.

## Tests and the quality gate

Do **not** use the production Compose database; use the disposable test database.

```powershell
cd path\to\CentralBrain
docker compose -f docker-compose.test.yml up -d --wait
$env:CENTRALBRAIN_TEST_DATABASE_URL = "postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_test"
.\.venv-dev\Scripts\Activate.ps1
pytest -q
powershell -File scripts\check.ps1
```

## Reprocess existing data (2.0 claims)

Upgrades memories to the 2.0 claim model. Super_admin only. Prefer a dry run, and prefer a throwaway copy for `--force` or `llm_enrich`.

```powershell
docker compose -p centralbrain exec app python scripts/reprocess.py --project Acme --dry-run
```

UI: **Projects → Reprocess**. MCP: `memory_reprocess` / `memory_reprocess_status`. See the in-app help for steps, heartbeats, and `MEMORY_AUTO_CLAIMS`.

## Eval lab

Golden questions per project (**Eval lab** in the sidebar, or `eval_question_save`). Run against a **copy** of Acme in the throwaway database, not against production (a run may persist `eval_runs` rows):

```powershell
$env:CENTRALBRAIN_DATABASE_URL = "postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_restore_rehearsal"
python scripts/run_eval.py --project Acme --ranker both
```


## Troubleshooting

### pgvector unavailable

Compose must use `pgvector/pgvector:pg16`. Check: `docker compose -p centralbrain exec postgres psql -U <db-user> -d <db-name> -c "CREATE EXTENSION IF NOT EXISTS vector;"`.

### Embedding dimension mismatch

If `MEMORY_EMBEDDING_DIMENSION` does not match `memories.embedding`, the app refuses to start. Align the env or migrate the column and reindex on a copy first.

### Embedding generation failure

Rows are still saved with `embedding_status=failed`. Keyword FTS continues to work. Fix the model, then reindex.

### Invalid token on login

Confirm the process on 8765 is this Compose app, the token matches an active unrevoked unexpired user, and `data/admin.token` was not rotated out of sync with the database.

### Port already in use

Another process holds 8765 or 5050. Stop it, or override `APP_HOST_PORT` / `PGADMIN_HOST_PORT` only if you intend to move the listener.

### Forbidden: project not assigned

Assign the project under **Users** or **Projects** (admin). Memberships created by older versions carry `admin` scope.

### Cursor cannot see tools

Server running? URL `http://127.0.0.1:8765/mcp` or the tunnel `/mcp`? Bearer token valid? Restart Cursor MCP after config changes.

### Cloudflare Tunnel errors

Service URL must be `http://app:8765`. `CLOUDFLARE_TUNNEL_TOKEN` in `.env`. Profile `tunnel` (or `cloudflare`) enabled. DNS CNAME points at the tunnel.

## Logging and metrics

JSON request logs redact bearer tokens, URL passwords, and similar secrets. Raw memory text and LLM prompts must not appear in those logs. Uvicorn still writes process logs to the container stdout: `docker compose -p centralbrain logs -f app`.

- `/metrics` — Prometheus text (request counts, durations, redis_up, fallback).
- **Admin → Search stats** (`/admin/search-stats`) — search and LLM token usage (super_admin). Raw LLM prompts are never persisted.

## Weekly eval and search honesty (2.2.0)

- The app runs every project's golden questions weekly (default **Monday 03:00** in `CENTRALBRAIN_EVAL_TZ`, `CENTRALBRAIN_EVAL_SCHEDULE`). Results are normal `eval_runs` rows with `config.trigger = "weekly"`, shown on **Eval lab** (`/eval`) with a schedule/baseline card, and exported on `/metrics` (`centralbrain_eval_metric`, `centralbrain_eval_regression`, `centralbrain_eval_last_run_timestamp_seconds`).
- A drop below `CENTRALBRAIN_EVAL_BASELINE` logs `ALERT eval_regression ...`, writes an `eval.regression` audit row and sets `centralbrain_eval_regression{project=...} 1`.
- Run it now (stores a run, does not move the weekly slot): `docker compose -p centralbrain exec app python -m central_brain.admin eval run-weekly`. Status: `... eval status`.
- Add an out-of-scope question: `... eval add-unknown Acme "How does Acme use Kafka?"` (idempotent).
- Search abstains ("no confident match / I don't know") when nothing matches well enough. To compare with 2.1 behaviour set `CENTRALBRAIN_ABSTAIN=off` and `up -d --no-deps app`. Thresholds are calibrated for `nomic-embed-text-v1.5`; recalibrate with the eval lab if the embedding model changes.

## Alerts

Alert conditions: process down (`/live`), readiness fail (`/ready`), backup failure, SLO burn (`/metrics`), and weekly eval regression (`/metrics`, 2.2.0). Optional scraper:

```powershell
powershell -File scripts\check-alerts.ps1
```

## Base image / OS CVEs

The app image is built from `python:3.12-slim` (Debian). The Dockerfile runs `apt-get upgrade` at build time and pins `setuptools>=78.1.1` (runtime 84.2.1). Rebuild periodically. Trivy may still report a setuptools 70.3.0 finding as a base-layer / SBOM false positive; confirm the runtime package inside the image before treating it as a ship blocker. Remaining Debian CVEs clear when Debian publishes patches and the image is rebuilt.

## Single-container mode

`docker-allinone/` remains the small-install path in this same project, not a second product:

```powershell
docker build -f docker-allinone/Dockerfile -t centralbrain .
```

Do not start it on 8765 beside the Compose app, and do not attach its volume to the Compose stack.

## Teams and spaces (2.4.0, Phase 11.1)

Team grants ship **off** (`CENTRALBRAIN_TEAMS=off`). With them off, 2.4.0
behaves like 2.3.0 plus the bot fast search path; private `bot-*` spaces work
either way because they use direct memberships.

Turn on after a verified deploy:

1. `docker compose -p centralbrain exec app python -m central_brain.admin teams seed`
   (creates owners/content/dev/coordination, Studio and team-* spaces; idempotent).
2. Add people and bots: `... admin teams add content <username>` (or `/admin/teams`).
3. Set `CENTRALBRAIN_TEAMS=on` in `.env`, then `docker compose -p centralbrain up -d --no-deps app`.
4. Spot-check: `... admin rbac check <bot> memory.read --project team-dev` must be denied
   for a content bot.

### Rolling back 2.4.0 → 2.3.0

The 2.3.0 app refuses to start on revision `0004_teams_spaces`, so move the
version marker first (keeps every row; the old app ignores the new tables):

```
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0003_rbac_bootstrap
docker tag centralbrain-app:pre-2.4.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Run the first command with the 2.4.0 image (before retagging). Team grants
stop applying on 2.3.0 (only the extra team access is lost). Upgrading again
later re-runs `0004` idempotently. A real `alembic downgrade` refuses while
any team, grant or non-client space exists.

## Bots (2.5.0, Phase 11.2)

Create each bot in **Bots → New bot** (`/admin/bots/new`, org admins): pick its
team and responsible person. The token is shown once: paste it into the bot's
CentralBrain MCP settings (`Authorization: Bearer <token>`), then ask the bot to
call `whoami`. Give the bot client projects (for example Acme) in Memberships.

- **New token**: issues a second token; the current one keeps working until the
  bot first uses the new one, or 72 hours at most. Paste the new token into the bot.
- **Quarantine**: stops the bot's tokens at once and hides its pending drafts.
  **Release** restores both.
- Bot writes to client/shared spaces arrive as drafts in Memories → Drafts; a
  person confirms them. Turn this off with `CENTRALBRAIN_BOT_DRAFT_POLICY=off`.

### Rolling back 2.5.0 → 2.4.0

```
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0004_teams_spaces
docker tag centralbrain-app:pre-2.5.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Run the first command with the 2.5.0 image still tagged `:local`. Data is kept;
new tables are ignored by 2.4.0. Rotated tokens that were already promoted keep
working; a pending (not yet used) second token does not work on 2.4.0.

## Code graph (3.1.0, Phase 12.1)

Structure only: names, kinds, paths, line numbers and edges from the client-side indexer (Graphify + our ASP.NET /
EF / config-key enrichers). Never code bodies, string literals or config values. See

- Ingest: `POST /api/code-graph/{space}/ingest?source=<name>` with a `centralbrain.code-graph/1` JSON body
  (write on the space; max 64 MB), or inside the container without a token:

      docker cp payload.json centralbrain-app-1:/tmp/payload.json
      docker exec centralbrain-app-1 python -m central_brain.code_graph.ingest_file /tmp/payload.json --space Acme --source acme-web --actor admin

- A full ingest marks anything not seen as removed (never hard-deletes); an incremental ingest reconciles only the
  files listed in `file_changes`. Links from memories to code entities in changed files are marked *stale*; the
  memories themselves are never edited.
- Refused: any `value`/`body`-like attribute (whole payload, 400). Dropped: labels that look like secrets. PII in
  names and paths is redacted.
- `GET /api/code-graph/{space}/status`: sources, entity counts by kind, edges, stale links, last runs.

### Memory ↔ code links and Code pages (3.4.0, Phase 12.4)

See [code-graph.md](code-graph.md#linking-memories-to-code-and-staleness). No migration.



### Optional OIDC SSO (4.6.0) — OFF by default

**No migration** (alembic stays at `0014_notifications`). SSO is **off** unless
`CENTRALBRAIN_SSO=on` and the issuer, client id/secret, redirect URI and a 32+ char
session secret are all set; otherwise `/sso/login` and `/sso/callback` return 404
and login stays bearer-token only. A default install has none of these set. Org admins
can check `GET /api/sso/status` (on/off/misconfigured, missing setting names only).
Enabling it is an explicit admin decision; see [sso.md](sso.md). SSO never creates users and
never issues or rotates tokens; API and MCP stay bearer-only.

### Rolling back 4.6.0 → 4.5.0

Image only (no schema change):

```powershell
docker tag centralbrain-app:pre-4.6.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```
### Analytics (4.5.0)

**No migration** (alembic stays at `0014_notifications`). Org-admin dashboard at
`/admin/analytics` (API `/api/analytics?days=N`): question volume, "I don't know"
rate, by space / person / surface / day, LLM usage, latest eval per space, and
unanswered topics (words in 3+ unanswered questions from 2+ people). Aggregates
only: question text, emails and snippets are never returned. Others get 403,
anonymous 401. See [analytics.md](analytics.md).

### Rolling back 4.5.0 → 4.4.0

Image only (no schema change):

```powershell
docker tag centralbrain-app:pre-4.5.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```
### Notifications (4.4.0)

Migration `0014_notifications`. In-app notification center at `/notifications`
(API `/api/notifications`, MCP `notifications_list` / `notifications_mark_read`).
Built on demand (at most once a minute per login) from existing data: pending
drafts and stale memory→code links in spaces you can write, confirmed meeting
action items due within 3 days or overdue, and eval regressions (space admins and
org admins). Each login sees only its own notifications. **Nothing is emailed or
posted**; there is no external channel in this release. See [notifications.md](notifications.md).

### Rolling back 4.4.0 → 4.3.0

```powershell
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0013_playbooks
docker tag centralbrain-app:pre-4.4.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Do not restore a dump onto a production database unless you mean to.
### SOP playbooks (4.3.0)

Migration `0013_playbooks`. Versioned step-by-step procedures per space. Every
edit is a new version; readers see only published versions, writers see drafts.
UI `/playbooks`, API `/api/playbooks`, MCP `playbooks_search` / `playbooks_get` /
`playbooks_save`. `company_ask` answers "how do we ..." questions from published
playbooks and cites them as `playbook:<slug>@vN`. See [playbooks.md](playbooks.md).

### Rolling back 4.3.0 → 4.2.0

Additive schema; playbooks stay in the database. Stamp with the 4.3.0 image,
then start 4.2.0:

```powershell
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0012_meetings
docker tag centralbrain-app:pre-4.3.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Do not restore a dump onto a production database unless you mean to.
### Meeting ingest (4.2.0)

Migration `0012_meetings`. Paste or upload meeting notes / transcripts
(`.txt`, `.md`, `.vtt`, `.docx`, up to 2 MB). The Memory Firewall checks the raw
text first (secrets and prompt injection refuse the ingest). Decisions and
action items found in the text become **pending drafts** that a person confirms
at `/memories/drafts`. UI `/meetings`, API `/api/meetings`, MCP `meetings_search`
/ `meetings_get` / `meetings_ingest`. See [meetings.md](meetings.md).

### Rolling back 4.2.0 → 4.1.0

Additive schema; meetings stay in the database. Stamp with the 4.2.0 image,
then start 4.1.0:

```powershell
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0011_decisions
docker tag centralbrain-app:pre-4.2.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Do not restore a dump onto a production database unless you mean to.
### Decision log (4.1.0)

Migration `0011_decisions`. First-class decisions (title, date, rationale,
status, citations). UI `/decisions`, API `/api/decisions`, MCP
`decisions_search` / `decisions_get` / `decisions_save`.
`company_ask` can cite accepted decisions. See [decisions.md](decisions.md).

### Rolling back 4.1.0 → 4.0.0

Additive schema; data in the new tables is kept. Stamp with the 4.1.0 image,
then start 4.0.0:

```powershell
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0010_people
docker tag centralbrain-app:pre-4.1.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Do not restore a dump onto a production database unless you mean to.

### People directory (4.0.0)

Migration `0010_people`. Directory of people (name, role, teams, projects,
expertise). UI `/people`, API `/api/people`, MCP `people_search` / `people_get`.
See [people.md](people.md).

### Rolling back 4.0.0 → 3.10.0

Additive schema; data in the new tables is kept. Stamp with the 4.0.0 image,
then start 3.10.0:

```powershell
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0009_code_graph
docker tag centralbrain-app:pre-4.0.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Only restore a dump onto a production database in a planned maintenance window.

### Path lookup and graph view (3.10.0)

No migration. Shortest path between two code entities and an interactive graph on the Code pages.

- MCP: `code_path(space, start, end, max_hops=6)`
- HTTP: `GET /api/code/path?project=&from=&to=&max_hops=6` (aliases: `/api/code-graph/path`,
  `/api/code-graph/{space}/path`)
- UI: neighborhood graph on `/code/entity/C-<id>` (add `?depth=2` for two hops, cap 80 nodes);
  path form at `/code/{space}/path?from=&to=`
- Names resolve by C-id, qualified name, or fuzzy match. Ambiguous names return candidates.
  Hop text is Graphify-style (`--uses-->`, `<--references--`). RBAC matches the other `code_*`
  tools.

### Rolling back 3.10.0 → 3.9.2

No migration:

```powershell
docker tag centralbrain-app:pre-3.10.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

### Rolling back 3.9.2 → 3.9.0

No migration:

```powershell
docker tag centralbrain-app:pre-3.9.2 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

3.9.0 also skipped MMR (the Vector conversion was not in that image). Search quality matches.

### Rolling back 3.9.1 → 3.9.0

No migration:

```powershell
docker tag centralbrain-app:pre-3.9.1 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

The 3.9.0 image still skipped MMR; search otherwise behaves the same. Eval baseline in `.env` stays
at the 3.9.1 values unless you change it back.

### Rolling back 3.9.0 → 3.8.0

No migration:

```powershell
docker tag centralbrain-app:pre-3.9.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Stored manifests stay as `module.manifest.json` module files; replays stay in the proposal's `metrics`.

### Rolling back 3.8.0 → 3.7.0

No migration:

```powershell
docker tag centralbrain-app:pre-3.8.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Task rows (`runtime_jobs` named `task:*`) stay and are ignored by 3.7.0.

### Rolling back 3.7.0 → 3.6.0

No migration. Either set the firewall to report-only (keeps 3.7.0):

```powershell
# .env: CENTRALBRAIN_FIREWALL=report
docker compose -p centralbrain up -d --no-deps app
```

or swap the image:

```powershell
docker tag centralbrain-app:pre-3.7.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Drafts made by the firewall stay in the drafts queue.

### Rolling back 3.6.0 → 3.5.0

No migration. Either turn the grounded block off (keeps 3.6.0):

```powershell
# .env: CENTRALBRAIN_GROUNDED=off
docker compose -p centralbrain up -d --no-deps app
```

or swap the image:

```powershell
docker tag centralbrain-app:pre-3.6.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

### Rolling back 3.5.0 → 3.4.0

No migration. Either switch only the ranker back (keeps 3.5.0):

```powershell
# .env: MEMORY_RANKER=rrf
docker compose -p centralbrain up -d --no-deps app
```

or swap the image:

```powershell
docker tag centralbrain-app:pre-3.5.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

### Rolling back 3.4.0 → 3.3.0

    docker tag centralbrain-app:pre-3.4.0 centralbrain-app:local
    docker compose -p centralbrain up -d --no-deps app

(No schema change. Links made on 3.4.0 stay in `memory_code_refs`; 3.3.0 does not show them.)

### Code graph read tools (3.3.0, Phase 12.3)

Bots and people can now ask the code graph through MCP (`code_search`, `code_impact`, ...) and `/api/code-graph/...`.
See [mcp-tools.md](mcp-tools.md#code-graph-tools-330). No migration.

### Rolling back 3.3.0 → 3.2.0

    docker tag centralbrain-app:pre-3.3.0 centralbrain-app:local
    docker compose -p centralbrain up -d --no-deps app

(No schema change; the alembic head stays `0009_code_graph`.)

### Client indexer (3.2.0, Phase 12.2)

See [code-graph.md](code-graph.md) for install, indexing, privacy and removing a code map. 3.2.0 has no migration.

### Rolling back 3.2.0 → 3.1.0

    docker tag centralbrain-app:pre-3.2.0 centralbrain-app:local
    docker compose -p centralbrain up -d --no-deps app

(No schema change; the alembic head stays `0009_code_graph`.)

### Rolling back 3.1.0 → 3.0.0

    docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0008_clients
    docker tag centralbrain-app:pre-3.1.0 centralbrain-app:local
    docker compose -p centralbrain up -d --no-deps app

3.0.0 ignores the `code_*` and `memory_code_refs` tables.

## Company Q&A and client records (3.0.0, Phase 11.6)

- **Ask** (`/ask`, `GET /api/ask?q=...`, MCP `company_ask`): searches every space the caller may read and answers
  only from confirmed memories, each point cited `[n]`. Not confident → "I don't know". No LLM is involved, so
  nothing is made up; drafts are never used.
- **Clients** (`/clients`): one record per client space (Acme first). Fields are maintained by people; the facts
  panel is computed from memory. Edit: admins and the space's Project admin.

### Rolling back 3.0.0 → 2.8.0

    docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0007_governance
    docker tag centralbrain-app:pre-3.0.0 centralbrain-app:local
    docker compose -p centralbrain up -d --no-deps app

2.8.0 ignores `client_records`.

## Governance (2.8.0, Phase 11.5)

`/admin/governance` lists the spaces you govern (admins: all; Project admins: theirs).

- **Retention:** per-space days for pending drafts, connector-made memories and logs. *Preview* shows counts,
  *Apply now* applies. `CENTRALBRAIN_RETENTION_AUTO=on` applies every 6 h (off by default). Retention never
  deletes memories.
- **PII report / access review:** counts and ids only. Access review flags disabled users with grants,
  never/long-unused tokens, quarantined bots and bots with admin scope. CSV download.
- **Export:** JSON download, audited in `governance_actions` and `audit_log`.
- **Delete a space's data:** admins only; type the space name and tick the box. A full export is written to
  `data/exports/pre-delete-<space>-<time>.json` first. The space, grants and audit log stay. Nothing schedules it.
  To undo, restore from the pre-delete export or a database backup (needs a person; not automatic).

### Rolling back 2.8.0 → 2.7.0

    docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0006_connectors
    docker tag centralbrain-app:pre-2.8.0 centralbrain-app:local
    docker compose -p centralbrain up -d --no-deps app

2.7.0 ignores the governance tables; a Gmail connector shows a run error on 2.7.0 ("not available yet").

## Connectors (2.6.0, Phase 11.3)

Connectors feed **drafts** into a space; nothing is confirmed automatically.
Secrets reject a file, personal data is redacted, and only hashes and counts
are kept about each file (no raw text).

### Add a folder connector

1. Pick one host folder and set it in `.env`, then recreate the app:
   ```
   CENTRALBRAIN_SOURCES_DIR=/path/to/your/documents
   docker compose -p centralbrain up -d --no-deps app
   ```
   It is mounted read-only at `/sources`.
2. **Connectors → New folder connector**: name, folder (relative to `/sources`,
   e.g. `.` or `SOPs`), target space, file types. It is created **paused**.
3. Press **Sync now** and review the drafts in Memories → Drafts. **Resume**
   (with schedule `every:60`) only when the drafts look right.

Native Google Docs (`.gdoc`) are link files and are skipped; they need the
Drive API connector (11.4).

### Connector secrets

Put secret files in `data/secrets/` (git-ignored, not in DB dumps; back them up
separately). A connector refers to one by file name (`secret_ref`).

### GitHub and Google Drive connectors (2.7.0)

Both are read-only and land as drafts in the chosen space, like folder connectors.

- **GitHub:** create a fine-grained personal access token limited to the selected repositories with
  *Contents: Read-only* (and *Metadata: Read-only*, added automatically). Save only the token in a file such as
  `data/secrets/github-pat`. In **Connectors** choose *GitHub*, enter `owner/name`, the secret file name and
  optionally paths (default `README.md, docs/, doc/, adr/, adrs/, architecture/, CHANGELOG.md`).
- **Google Drive:** create a Google Cloud OAuth client (Desktop app), enable the Drive API, authorise once for scope
  `https://www.googleapis.com/auth/drive.readonly` and save `{"client_id": ..., "client_secret": ...,
  "refresh_token": ...}` as e.g. `data/secrets/google-drive.json`. In **Connectors** choose *Google Drive* and paste
  the folder ID (the part after `/folders/` in the Drive URL).
- Connectors start paused. Press **Sync now** once, review the drafts, then **Resume** to follow the schedule.
- Rate limits are respected automatically (Retry-After / backoff). Bad credentials show as a run error without the
  credential; after 3 failed runs the connector pauses itself.

### Gmail connector, label-only (2.8.0)

1. In Gmail create a label named `CentralBrain` and put only the emails you want to share under it.
2. Google Cloud: OAuth client (Desktop app), Gmail API enabled, authorise once for
   `https://www.googleapis.com/auth/gmail.readonly`; save `{"client_id", "client_secret", "refresh_token"}` as e.g.
   `data/secrets/google-gmail.json`.
3. **Connectors** → *Gmail (one label only)*, label `CentralBrain`, secret file name, target space. It starts paused;
   **Sync now** once and review the drafts.

Addresses in From/To/Cc are never read; attachments are skipped; PII in subject and body is redacted.

### Rolling back 2.7.0 → 2.6.0

No schema change: `docker tag centralbrain-app:pre-2.7.0 centralbrain-app:local` then
`docker compose -p centralbrain up -d --no-deps app`. GitHub/Drive connectors stay in the database; 2.6.0 cannot run
them (their sync shows an error) but folder connectors keep working.

### Rolling back 2.6.0 → 2.5.0

```
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0005_bots_tokens
docker tag centralbrain-app:pre-2.6.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Connector tables are ignored by 2.5.0. Memories already confirmed from a
connector keep source `connector` and stay readable; pending connector drafts
cannot be confirmed on 2.5.0 (they wait for 2.6.0). Pause connectors before rolling back.
