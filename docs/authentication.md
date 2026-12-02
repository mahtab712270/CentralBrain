# Authentication and access control

## Token model

| Concept | Detail |
|---------|--------|
| Auth type | Bearer token only (no passwords) |
| Storage | `users.token_hash` = SHA-256 hex of the token |
| Presentation | Plaintext shown **once** on create/regenerate |
| Transport (UI) | Login form → HttpOnly cookie `centralbrain_token` (`Secure` when `CENTRALBRAIN_COOKIE_SECURE` is set) |
| Transport (MCP/API) | `Authorization: Bearer <token>` |

Never commit tokens to git. Treat `admin.token` like a password.

## Bootstrap (first super admin)

On first DB init, if no `super_admin` exists:

1. Username from `CENTRALBRAIN_ADMIN_USER` (default `admin`)
2. Token from `CENTRALBRAIN_ADMIN_TOKEN`, else existing `admin.token` file, else generate new and write the file
3. Insert user with `role=super_admin`

Later users are created only via the **Users** web UI (or equivalent DB helpers in tests).

## Roles (RBAC, 2.1.0)

Global role (`users.role`):

| Role | UI label | Capabilities |
|------|----------|--------------|
| `super_admin` | Owner | Everything: all projects, users (including other super_admins), reprocess, backup/restore, settings |
| `admin` | Org admin | Users, projects, memberships and tokens for everyone except super_admins; audit and search stats. No implicit project data access; no reprocess/backup |
| `user` | Member | Only what project roles grant |
| `service` | Bot | Like Member, but bearer token on `/mcp` and `/api/*` only (no UI, no cookie); project role capped at Editor; new tokens expire after 90 days |

Project role (`user_projects.scope`):

| Value | UI label | Allows |
|-------|----------|--------|
| `read` | Viewer | Search, context, read memories/modules/links/drafts/evals |
| `write` | Editor | Viewer + save/update/supersede/verify, drafts, modules, links, feedback, eval questions and runs |
| `admin` | Project admin | Editor + delete, resolve conflicts, approve learning proposals, manage members, edit the project, own-project audit and search stats |

The full matrix is code-defined in `central_brain/rbac.py` (`python -m central_brain.admin rbac matrix`). Every MCP tool and HTTP route declares a permission. 2.0 memberships are all `admin`, so existing users keep every action.

`CENTRALBRAIN_RBAC_MODE`: `enforce` (default) returns 403 / MCP `{"error": "Forbidden: <permission> ..."}`; `shadow` records `rbac.would_deny` in `audit_log` and allows what 2.0 allowed. Missing membership and super_admin-only actions are always enforced.

Status:

- `active` — can authenticate
- `disabled` — token rejected; cannot log in

The last active `super_admin` cannot be disabled or demoted. Only a super_admin can grant or remove super_admin.

## Project membership

Table `user_projects (user_id, project, scope)`.

- Org admins manage memberships on the user page or the project **Members** table; project admins manage Members and Bots of their own project.
- Unassigned project access returns **403** / MCP `{"error":"Forbidden: project not assigned"}`.
- Admin CLI (inside the app container): `python -m central_brain.admin projects grant <user> <project> viewer|editor|admin`.

## User profile fields (DB)

Stored on `users`:

- `display_name`
- `email` (optional; basic `@` validation)
- `notes` (secret-scan applied)

Navbar shows `display_name` if set, otherwise `username`.

## Regenerating tokens

Admin opens user → **Regenerate token**:

- New plaintext shown once
- Old token stops working immediately (hash replaced)

If admin regenerates their own token, update `admin.token` / env and Cursor headers accordingly. Prefer syncing the file with the DB hash if you keep using the file.

## Security notes

- Localhost-only by default (Compose publishes `127.0.0.1` for app, Postgres, pgAdmin)
- Parameterized SQL everywhere
- Keyword **and** semantic search apply project ACL in SQL (no cross-project vector leakage)
- Embeddings generated locally — memory text is not sent to cloud embedding APIs
- Secret content rejected on memory/notes/description writes
- Do not expose ports to LAN without additional controls
- Optional public HTTPS via Cloudflare Tunnel; still gated by bearer tokens
