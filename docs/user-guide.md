# User guide — CentralBrain

How to **store** durable project knowledge and **use** it later (web UI + Cursor).

## Where to open it

| What | URL |
|------|-----|
| Web UI (public) | https://memory.example.com/login |
| Web UI (this PC) | http://127.0.0.1:8765/login |
| Cursor MCP | `https://memory.example.com/mcp` |

You authenticate with a **bearer token** (no password). Each person should have their own user/token.

---

## 1. Log in (web)

1. Open the login page.
2. Paste your token (admin token, or the token shown when your user was created/regenerated).
3. After login you see **Memories**, **Modules**, **Projects**, **Search**, and (admins only) **Users** + **Search stats**.

Logout: **Logout** in the topbar (clears the session cookie).

---

## 2. Admin: create a user for Cursor

1. Log in as **admin** (super_admin).
2. **Users** → **Create user**.
3. Set username (e.g. `alice`), optional display name / email / notes.
4. Optionally list initial projects (comma-separated), e.g. `Acme`.
5. Submit — **copy the token immediately** (shown once).
6. Assign more projects later on that user’s page if needed.

Regenerate a lost token: open the user → **Regenerate token** (old token stops working).

Disable someone: user page → set status **disabled**.

---

## 3. Projects

Memories always belong to a **project** name (e.g. `Acme`, `centralbrain`).

| Who | Can |
|-----|-----|
| Admin | Create / rename / delete projects; assign users |
| User | See only **assigned** projects; read/write memories there |

**Create a project (admin):** Projects → New → name + optional description.

**Assign a user (admin):** Users → open user → assign project name, **or** Projects → open project → assign user.

Without an assignment, a normal user gets **Forbidden** when saving or loading that project.

---

## 4. Store data (memories)

Store only **durable** engineering facts that should survive chats:

- Architecture choices, conventions, API/DB contracts  
- Business rules that affect code  
- Known bugs / workarounds  
- Confirmed workflow preferences  

**Do not store:** passwords, API keys, tokens, full chat dumps, one-off debug noise.

### In the web UI

1. **New** (or Memories → New).
2. Fill:
   - **Project** — must be assigned to you (or any name if admin)
   - **Category** — e.g. `architecture`, `decision`, `convention`, `database`, `api`, `bug`, `business_rule`, `infrastructure`, `preference`, `workflow`
   - **Importance** — 1–5 (higher = more important in context)
   - **Source** — prefer `developer_confirmed` when a human affirmed the fact
   - **Content** — the durable fact (clear, short)
3. Save.

### In Cursor (MCP)

Configure once in `%USERPROFILE%\.cursor\mcp.json`:

```json
"centralbrain": {
  "url": "https://memory.example.com/mcp",
  "headers": {
    "Authorization": "Bearer PASTE_YOUR_USER_TOKEN"
  }
}
```

Restart Cursor MCP / reload after changing the file.

Then ask the agent to save, or call tool **`memory_save`**:

| Argument | Example |
|----------|---------|
| `project` | `Acme` |
| `category` | `architecture` |
| `content` | `Acme ERP uses layered services; UI talks only to BFF.` |
| `importance` | `5` |
| `source` | `developer_confirmed` |

Secret-looking text is **rejected** by the server.

---

## 4b. Store reusable modules (feature packs)

**Memories** = short durable facts.  
**Modules** = full feature packs (code, UI, docs, config files) you can copy into another project.

### In the web UI

1. **Modules** → **New module**.
2. Fill project, slug (`jwt-auth`), title, category, stack, version, incorporate notes.
3. Open the module → **Add file** for each path (e.g. `src/Auth/JwtService.cs`).
4. **Download ZIP** when you want a local archive.

### In Cursor (MCP)

| Goal | Tool |
|------|------|
| Create pack | `module_save` |
| Add/replace a file | `module_file_save` |
| List packs | `module_list` |
| Find a pack | `module_search` |
| Pull full tree into another project | `module_get` |

**Incorporate flow:** in the *target* repo, call `module_get(module_id)`, write each file’s `path`/`content` into the workspace, then follow `incorporate_notes`.

---

## 5. Use stored data

### Start of work on a project (Cursor)

Call **`memory_context`** with the project name:

```text
project: Acme
```

Returns up to 12 **active** memories plus **`context_text`** (compact summary: architecture, decisions, business rules, conventions, known issues). Use this at the start of a coding session.

### Search (UI or Cursor)

Semantic hybrid search is the default (Postgres FTS + local pgvector). Exact words in the stored memory are not required.

- **UI:** Search → query, optional project/category, **Mode** (`hybrid` / `keyword` / `semantic`).
- **Cursor:** tool **`memory_search`** with `query`, optional `project`, `category`, `limit`, `mode` (default `hybrid`).

Only **active** memories appear in normal search/context (not superseded/archived). New saves get a local embedding when possible (`embedding_status` on the memory row / UI badge).

### Browse (UI)

**Memories** → filter by project and status → open a row for full content and actions.

---

## 6. Change or remove memories

| Goal | How |
|------|-----|
| Fix typo / tweak importance / status | UI **Edit**, or Cursor **`memory_update`** |
| Decision changed; keep history | UI **Supersede**, or Cursor **`memory_supersede`** (old → superseded, new row created) |
| Remove permanently | UI **Delete**, or Cursor **`memory_delete`** |

Prefer **supersede** over silent rewrite when the fact itself changed.

### Analyze before AI writes

When the agent *infers* a fact (not confirmed by you):

1. Call **`memory_analyze`** — read-only decision + reason.
2. If action is `SAVE` / `UPDATE` / `SUPERSEDE`, call **`memory_commit`** with that action.
3. If `REVIEW` or you disagree, use the UI **Analyze** page or confirm with `memory_save` (`developer_confirmed`).

UI: **Analyze** in the sidebar (`/memories/analyze`).

---

## 7. MCP tools cheat sheet

| Tool | Purpose |
|------|---------|
| `memory_context` | Load top active memories + `context_text` for a project (pruned to a token budget; `focus_query`, `detail`) |
| `memory_prune` | List stale / low-value archive candidates (dry run by default); archive-only, restorable |
| `memory_search` | Hybrid / keyword / semantic search (default hybrid) |
| `memory_save` | Insert a durable memory (also indexes embedding when possible) |
| `memory_update` | Patch content / importance / status |
| `memory_supersede` | Replace with trail |
| `memory_delete` | Hard delete |
| `memory_analyze` | Rule-based decision (no write): SAVE/UPDATE/SUPERSEDE/IGNORE/REVIEW |
| `memory_commit` | Apply an analyze action (writes only for SAVE/UPDATE/SUPERSEDE) |
| `module_list` | List feature modules for a project |
| `module_search` | FTS over modules + file content |
| `module_get` | Full module + files (for incorporate) |
| `module_save` | Create module metadata |
| `module_update` | Patch module metadata |
| `module_file_save` | Add/replace a file |
| `module_file_delete` | Remove a file |
| `module_delete` | Hard delete module |

All calls use your bearer token; access is limited to **assigned projects** (admins see all).

---

## 8. Roles (quick)

| Role | Memories / projects | Users admin | Search stats / AI usage |
|------|---------------------|-------------|-------------------------|
| `super_admin` | All | Yes | Yes (`/admin/search-stats`) |
| `user` | Assigned projects only | No | No |

---

## 9. Day-to-day checklist

**Admin**

1. Keep Docker running (and the tunnel, if you use one: `docker compose --profile cloudflare up -d`).
2. Create users and assign projects.
3. Give each person their token for Cursor.
4. Optionally review **Admin → Search stats** for search volume and AI token usage (super_admin).

**Developer (e.g. alice)**

1. Put your token in Cursor `mcp.json` (URL `http://127.0.0.1:8765/mcp`, or your own HTTPS hostname).
2. Confirm you are assigned to the project you will use.
3. At session start: `memory_context(project)`.
4. Ask natural-language questions via `memory_search` (hybrid finds paraphrases).
5. When a durable fact is confirmed: `memory_save` (or UI **New**).
6. When a fact changes: `memory_supersede`.

**Ops**

```powershell
docker compose --profile cloudflare up -d --build
Get-Content .\data\admin.token
Invoke-RestMethod https://memory.example.com/health
# Optional: backfill embeddings after upgrades
docker compose -p centralbrain exec app python scripts/reindex_embeddings.py
```

Backup / restore / troubleshooting: [operations.md](operations.md).

---

## 10. Related docs

| Doc | Topic |
|-----|--------|
| [Getting started](getting-started.md) | Install, tunnel, first login |
| [Authentication](authentication.md) | Tokens and roles |
| [Web UI](web-ui.md) | All screens and routes |
| [MCP tools](mcp-tools.md) | Full tool reference |
| [Agent notes](../AGENTS.md) | How Cursor agents should use memory |
| [Acme examples](examples-acme.md) | Sample flows |
