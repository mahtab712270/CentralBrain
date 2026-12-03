# Notifications (4.4.0)

Added in 4.4.0. Migration `0014_notifications` (additive).

## Where

- UI `/notifications` (mark one or all read), nav item "Notifications".
- API `GET /api/notifications[?unread=1]`, `POST /api/notifications/{id}/read`,
  `POST /api/notifications/read-all`.
- MCP `notifications_list`, `notifications_mark_read`.

## What creates a notification

Generated on demand for the person looking (at most once a minute), from data
already in the database. A `dedupe_key` keeps it idempotent.

| Kind | Who | Source |
|------|-----|--------|
| `draft_review` | write/admin in the space, org admins | pending `memory_drafts` (new drafts → new notice) |
| `stale_code_link` | write/admin in the space | `memory_code_refs.stale` on active memories |
| `action_due` | write/admin in the space | confirmed meeting action items due within 3 days or overdue |
| `eval_regression` | space admins, org admins | `eval.regression` audit rows (last 14 days) |

Bots get none. Each login sees and marks only its own rows.

## No external sends

There is no email, Slack, or chat sender. A later release may add an
explicitly configured channel; this one never sends anything off the server.

## Rollback

`downgrade` refuses while rows exist; use `--rollback-stamp 0013_playbooks`.