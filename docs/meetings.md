# Meeting ingest (4.2.0)

Added in 4.2.0. Migration `0012_meetings` (additive).

## Use

- UI: `/meetings` (list + search), `/meetings/new` (paste or upload), `/meetings/{id}`.
- API: `GET/POST /api/meetings`, `GET /api/meetings/{id}`,
  `POST /api/meetings/{id}/items/{item_id}/decision`. `POST` accepts JSON
  (`project`, `title`, `text`, `occurred_on`, `source_name`, `media_type`) or a
  multipart form with a `file`.
- MCP: `meetings_search`, `meetings_get`, `meetings_ingest`.

## Formats

`.txt`, `.md`, `.vtt` (speaker names kept, timings/notes dropped), `.docx`
(headings kept), or pasted text. Limit 2 MB / 400,000 characters. Only the
normalized text and the file name are stored; the original file is not kept.

## What is extracted

Rule-based, deterministic, no LLM: lines like `Decision: ...`, "we decided ...",
bullets under a "Decisions" heading, `Action: ... @owner by 2026-12-31`,
`[ ] item`, `Name will ...`. At most 50 items per meeting.

## Humans stay in control

1. The Memory Firewall screens the raw text **before** extraction. Secrets and
   prompt-injection text refuse the ingest (`CENTRALBRAIN_FIREWALL=report`
   records it as `flagged` instead). Personal data marks the meeting `review`.
2. Each item becomes a **pending memory draft** (`decision` or `workflow`
   category, source `conversation`). A person confirms it on `/memories/drafts`.
3. A decision item can also be turned into a **proposed** decision
   (`Propose decision`); someone still accepts it on `/decisions`.

## Access

Same as other spaces: anonymous 401; an explicit space you cannot access is
403; a meeting id in a hidden space is 404. Ingest needs write access to the
space (not bots, not read-only users).

## Schema and rollback

`meetings`, `meeting_items`. `downgrade` refuses while rows exist. Roll back the
app with `--rollback-stamp 0011_decisions` (see [operations.md](operations.md)).