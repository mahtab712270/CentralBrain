# Getting started

Docker is the supported runtime. The Compose project is `centralbrain`. See [operations.md](operations.md) for start, stop, backup, restore, and upgrade.


## Requirements

- Windows, macOS, or Linux
- No cloud embedding APIs (local fastembed / ONNX)
- **Either** Docker Desktop (or Docker Engine + Compose) **or** Python **3.11+** (3.12 tested) plus a reachable PostgreSQL with **pgvector**

## Option A: Docker Compose (supported runtime)

```bash
cp .env.example .env   # then set POSTGRES_PASSWORD, REDIS_PASSWORD and PGADMIN_DEFAULT_PASSWORD
docker compose -p centralbrain up -d
```

`docker-compose.yml` starts **app**, **postgres** (Postgres 16 + pgvector, internal only; not published on the host), **pgAdmin**, **Redis**, and a **backup** job, and bind-mounts `./data` → `/data` (admin token). Optional profiles: `ollama`, `tunnel` (alias `cloudflare`). For local development on separate ports and volumes, use `docker-compose.dev.yml` (see [operations.md](operations.md)).

On first start the stack:

1. Starts healthy `postgres` (`pgvector/pgvector:pg16`)
2. App connects via `CENTRALBRAIN_DATABASE_URL` (built by Compose from your `POSTGRES_*` values), runs `CREATE EXTENSION vector`, initializes schema (memories + tsvector FTS + embedding columns, users, projects, modules)
3. Bootstraps a **super_admin** user
4. Writes `/data/admin.token` on the host bind mount (unless `CENTRALBRAIN_ADMIN_TOKEN` is set)
5. Listens inside the container on `0.0.0.0:8765`, published as `http://127.0.0.1:8765` on the host

Read the admin token:

```powershell
Get-Content .\data\admin.token
# or:
docker compose -p centralbrain exec app cat /data/admin.token
```

Useful commands:

```powershell
docker compose --profile cloudflare logs -f
docker compose --profile cloudflare down
```

After editing source, rebuild: `docker compose --profile cloudflare up --build -d`.

Stop any native `python -m central_brain` on port 8765 before starting Compose (one listener only).

## Cloudflare Tunnel (`memory.example.com`)

Expose the Docker stack on HTTPS without opening host ports. Requires zone `example.com` already on Cloudflare.

### One-time Cloudflare dashboard setup

1. **Networking** → **Tunnels** → **Create Tunnel** (Cloudflared), name e.g. `centralbrain`
2. Copy the **tunnel token** (`eyJ...`)
3. **Add route** → Published application:
   - Subdomain: `memory`, domain: `example.com`
   - **Service URL:** `http://app:8765`  
     (Compose service DNS name. Do **not** use `http://localhost:8765` — that would hit the `cloudflared` container itself.)
4. Cloudflare creates CNAME `memory` → `<tunnel-id>.cfargotunnel.com`
5. Optional: Cache Rule → **Bypass** for `memory.example.com` (authenticated / dynamic; do not cache `/mcp`)
6. **Network → Maximum Upload Size** → at least **100 MB** (Free/Pro default). The app allows module files up to 50 MB; a lower Cloudflare cap returns **413**.

### Deploy `.env` and Compose profile

```powershell
# .env next to docker-compose.yml:
#   CLOUDFLARE_TUNNEL_TOKEN=<paste token>
#   CENTRALBRAIN_COOKIE_SECURE=1
docker compose --profile cloudflare up --build -d
```

| URL | Purpose |
|-----|---------|
| https://memory.example.com/login | Public UI |
| https://memory.example.com/mcp | Cursor MCP endpoint |
| http://127.0.0.1:8765 | Local UI (still published on localhost) |

Admin token on the host:

```powershell
Get-Content .\data\admin.token
```

Verify: tunnel **Healthy** in the dashboard; `Invoke-RestMethod https://memory.example.com/health` returns `{"status":"ok"}`.

Anyone on the internet can reach the hostname; access is gated by bearer tokens. Optional later: Cloudflare Access in front of the hostname.

Stop tunnel + app:

```powershell
docker compose --profile cloudflare down
```

## Option B: Native Python install

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Linux/macOS:

```bash
cd /path/to/centralbrain
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Start the server (native)

Postgres must be running (for example the Compose `postgres` service published on `127.0.0.1:5433` with `docker-compose.host-pg-port.yml`). Set the DSN:

```powershell
$env:CENTRALBRAIN_DATABASE_URL = "postgresql://USER:YOUR_PASSWORD@127.0.0.1:5433/DBNAME"
python -m central_brain
```

On first start the process:

1. Creates `~/.centralbrain/` if needed (admin token path)
2. Initializes PostgreSQL schema (memories, users, projects, modules, tsvector FTS + pgvector embeddings)
3. Bootstraps a **super_admin** user
4. Writes `~/.centralbrain/admin.token` (unless `CENTRALBRAIN_ADMIN_TOKEN` is set)
5. Listens on `http://127.0.0.1:8765`

Keep this process running while using Cursor or the UI.

## First login (super admin)

1. Open [http://127.0.0.1:8765/login](http://127.0.0.1:8765/login)
2. There is **no sidebar** until you authenticate
3. Paste the admin token:
   - **Docker:** `Get-Content .\data\admin.token`
   - **Native (Windows):** `%USERPROFILE%\.centralbrain\admin.token`
   - **Native (macOS/Linux):** `~/.centralbrain/admin.token`
4. After login you should see Memories, Projects, Users, Search, and **Search stats** (super_admin)
## Create a normal user

1. Go to **Users** → **Create user**
2. Fill username, optional display name / email / notes
3. Optionally set initial projects (comma-separated), e.g. `Acme`
4. Submit — a **one-time bearer token** is shown
5. Copy it immediately (it is not stored in plaintext)

## Connect Cursor

Edit `%USERPROFILE%\.cursor\mcp.json` (or your Cursor MCP config) and add:

**Local Docker / native:**

```json
"centralbrain": {
  "url": "http://127.0.0.1:8765/mcp",
  "headers": {
    "Authorization": "Bearer PASTE_USER_OR_ADMIN_TOKEN"
  }
}
```

**Cloudflare Tunnel:**

```json
"centralbrain": {
  "url": "https://memory.example.com/mcp",
  "headers": {
    "Authorization": "Bearer PASTE_USER_OR_ADMIN_TOKEN"
  }
}
```

Notes:

- The HTTP server must already be running (and the tunnel profile if using the public URL)
- Each developer should use **their own** token
- That user can only access **assigned projects** (super_admin can access all)

## Verify

```powershell
pytest -q
Invoke-RestMethod http://127.0.0.1:8765/health
# Optional after upgrades / empty embeddings:
docker compose -p centralbrain exec app python scripts/reindex_embeddings.py
```

In Cursor, call `memory_context` with `project: "Acme"` after assigning that project to your user. Use `memory_search` with a natural-language query (default hybrid).

## Next

- [User guide](user-guide.md) — store and use memories day to day
- [Authentication & access](authentication.md)
- [Web UI](web-ui.md)
- [MCP tools](mcp-tools.md)
- [Acme examples](examples-acme.md)
