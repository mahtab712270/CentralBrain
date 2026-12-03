# Decision log (4.1.0)

Added in 4.1.0. First-class decisions, distinct from
`memories.category = 'decision'`. A decision has a title, optional date,
rationale, optional `decided_by` person, status (`proposed`, `accepted`,
`superseded`, `deprecated`), an optional `supersedes_id`, and citations to
memories, code, docs, URLs, or playbooks.

## URLs

- UI list: `/decisions`
- New record (space writers): `/decisions/new`
- One decision: `/decisions/{id}`
- HTTP: `GET /api/decisions?project=&q=&status=&limit=`
- HTTP: `GET /api/decisions/{id}`
- HTTP: `POST /api/decisions` and `PATCH /api/decisions/{id}`

## MCP

- `decisions_search(q="", project="", status="", limit=50)`
- `decisions_get(decision_id)`
- `decisions_save(...)` (write)

## Visibility and writes

Read: spaces the caller may already read (`memory.read`). An explicit `project`
the caller cannot access is 403; a hidden id is 404. Write: space
`memory.write` or org admin. Service accounts cannot write. Citations to
memories or code the caller cannot read are stripped from the response. Notes
and rationale use the existing secret-looking-text check.

`company_ask` attaches related **accepted** decisions in a `decisions` list
(and after memory sources when the question was already answered). It does not
change the memory ranker or turn an "I don't know" into an answer.

## Schema and rollback

Migration `0011_decisions` (decisions, decision_citations). Additive.
`downgrade` refuses while rows exist. Rollback:

```powershell
docker compose -p centralbrain run --rm --no-deps app python -m central_brain.db.migrate --rollback-stamp 0010_people
docker tag centralbrain-app:pre-4.1.0 centralbrain-app:local
docker compose -p centralbrain up -d --no-deps app
```

Run the stamp with the 4.1.0 image (it knows the revision), then start 4.0.0.
The tables and their data are kept; the 4.0.0 app ignores them. Do not restore a
dump onto a production database unless you mean to.
