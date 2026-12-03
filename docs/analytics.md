# Analytics (4.5.0)

Added in 4.5.0. **No migration**: built from `memory_search_logs`,
`memory_llm_usage_logs` and `eval_runs`.

## Where and who

- UI `/admin/analytics?days=30` (nav: Admin → Analytics), API `GET /api/analytics?days=N` (1–365).
- Org admins only (`super_admin`, `admin`). Everyone else gets 403; anonymous gets 401.

## What it shows

- Questions, "I don't know" (abstentions), abstain rate, distinct people, p50/p95
  latency, errors for the window.
- Breakdown by space, by person (login name only), by surface (ui/api/mcp), per day.
- LLM calls/tokens/failures by purpose.
- Latest eval per space (R@5, R@10, MRR, IDK).
- **Unanswered topics**: single words that appear in at least 3 abstained questions
  from at least 2 different people.

## Privacy rules

- Aggregates only. Question text, answers, emails and snippets are never returned.
- Topic words are taken after PII masking (emails, phones, IDs), words with digits
  and anything that looks like a secret are dropped, and a word used by only one
  person never appears.

## Rollback

No schema change: roll back by image only (`--rollback-stamp 0014_notifications`
is a no-op stamp).
