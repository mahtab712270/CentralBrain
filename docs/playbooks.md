# SOP playbooks (4.3.0)

Added in 4.3.0. Migration `0013_playbooks` (additive).

## Use

- UI: `/playbooks` (list/search), `/playbooks/new`, `/playbooks/{id}` (steps,
  version history, publish, retire, edit = new version).
- API: `GET/POST /api/playbooks`, `GET/PATCH /api/playbooks/{id}[?version=N]`,
  `POST /api/playbooks/{id}/publish[?version=N]`, `POST /api/playbooks/{id}/retire`.
- MCP: `playbooks_search`, `playbooks_get`, `playbooks_save`.

## Model

A playbook belongs to a space and has a unique slug there. Steps are Markdown.
Each save adds a numbered **version**; nothing is visible to readers until a
version is **published** (`current_version`). A **retired** playbook is hidden
from readers and cannot be edited. Playbook text is refused if it looks like a
secret or like instructions to the AI.

## Answers and citations

`company_ask` (UI `/ask`, `/api/ask`, MCP `company_ask`) checks published
playbooks in spaces the caller can read. A playbook matches when at least two
question words are in its title/summary and most question words are in its text.
If memories answer the question, matching playbooks are added as extra sources.
If no memory answers it but a playbook matches, the playbook answers, cited as
`playbook:<slug>@vN`. Drafts, retired playbooks and other spaces are never used.
Decision citations (`kind: playbook`) can point at the same reference.

## Access

Anonymous 401; explicit space you cannot access 403; hidden id or hidden draft
404. Create/edit/publish/retire need write access to the space (not bots).

## Rollback

`downgrade` refuses while rows exist; use `--rollback-stamp 0012_meetings`
(see [operations.md](operations.md)).