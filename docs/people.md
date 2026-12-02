# People directory (4.0.0)

Company-brain Wave B checkpoint 1. A searchable directory of people: name, role,
status, email, notes, optional link to a login, team and project relationships,
and “who knows what” (manual topics plus topics derived from memories and code
links in spaces the caller can read).

## URLs

- UI list and search: `/people`
- New record (space or org admins): `/people/new`
- One person: `/people/{id}`
- HTTP: `GET /api/people?q=&team=&project=&status=&limit=`
- HTTP: `GET /api/people/{id}`
- HTTP: `POST /api/people` and `PATCH /api/people/{id}` (write)

## MCP

- `people_search(q="", team="", project="", status="", limit=50)`
- `people_get(person_id)`

## Visibility

A record is visible when the caller is an org admin, is the linked login, shares
a project or team with the linked login, or the person is explicitly related to
a project or team the caller can already see. Hidden records 404; they are not
distinguished from missing ones. Derived expertise only includes memories and
code in spaces the caller can read.

## Writes

Org admins can create and edit any record and can link or unlink a login.
A space admin can create or edit records for projects they admin, and cannot
assign a project they do not admin. Service accounts cannot write. Notes go
through the same secret-looking-text check as user notes.

## Schema and rollback

Migration `0010_people` (people, people_teams, people_projects, people_expertise).
Additive. `downgrade` refuses while rows exist. Rollback:

```powershell
docker tag centralbrain-app:pre-4.0.0 centralbrain-app:local
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0009_code_graph
docker compose -p centralbrain up -d --no-deps app
```

Run the stamp with the 4.0.0 image (it knows the revision), then start 3.10.0.
The tables and their data are kept; the 3.10.0 app ignores them. Only restore a dump onto a production database in a planned maintenance window.
