"""In-app notifications (Wave B 4.4.0). No external sends: nothing here emails or posts."""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from central_brain.db.util import utc_now
from central_brain.models import User, ValidationError

KINDS = ("draft_review", "stale_code_link", "action_due", "eval_regression")
ACTION_DUE_DAYS = 3
EVAL_LOOKBACK_DAYS = 14
_REFRESH_EVERY = 60.0
_LIST_CAP = 200
_last_refresh: dict[tuple[int, int, str], float] = {}
_lock = threading.Lock()


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


class NotificationsMixin:
    def _notif_scopes(self, user: User) -> dict[str, str]:
        if user.is_org_admin:
            with self.connect() as conn:  # type: ignore[attr-defined]
                rows = conn.execute("SELECT name FROM projects").fetchall()
            return {str(r["name"]): "admin" for r in rows}
        return dict(self.effective_project_scopes(user))  # type: ignore[attr-defined]

    def refresh_notifications(self, user: User, *, force: bool = False,
                              today: date | None = None) -> int:
        """Create any missing notifications for this login from current data. Idempotent."""
        if user.is_service:
            return 0
        now_t = time.monotonic()
        with _lock:
            key = (id(self), int(user.id), str(user.username))
            if not force and now_t - _last_refresh.get(key, -1e9) < _REFRESH_EVERY:
                return 0
            _last_refresh[key] = now_t
        scopes = self._notif_scopes(user)
        writable = sorted(p for p, s in scopes.items() if s in ("write", "admin"))
        admin_of = sorted(p for p, s in scopes.items() if s == "admin")
        today = today or datetime.now().date()
        new: list[dict[str, Any]] = []
        with self.connect() as conn:  # type: ignore[attr-defined]
            if writable:
                for r in conn.execute(
                    "SELECT project, count(*) AS n, max(id) AS last_id FROM memory_drafts "
                    "WHERE status = 'pending' AND project = ANY(%s) GROUP BY project",
                    (writable,),
                ).fetchall():
                    n = int(r["n"])
                    new.append({
                        "kind": "draft_review", "project": r["project"],
                        "title": f"{n} draft{'s' if n != 1 else ''} awaiting review in {r['project']}",
                        "href": "/memories/drafts", "key": f"draft_review:{r['project']}:{r['last_id']}",
                        "payload": {"pending": n},
                    })
                for r in conn.execute(
                    "SELECT m.project, count(*) AS n, max(c.id) AS last_id FROM memory_code_refs c "
                    "JOIN memories m ON m.id = c.memory_id WHERE c.stale AND m.status = 'active' "
                    "AND m.project = ANY(%s) GROUP BY m.project",
                    (writable,),
                ).fetchall():
                    n = int(r["n"])
                    new.append({
                        "kind": "stale_code_link", "project": r["project"],
                        "title": f"{n} memory→code link{'s' if n != 1 else ''} went stale in {r['project']}",
                        "href": f"/code?project={r['project']}", "key": f"stale:{r['project']}:{r['last_id']}",
                        "payload": {"stale": n},
                    })
                try:
                    rows = conn.execute(
                        """
                        SELECT i.id, i.text, i.owner, i.due_on, m.id AS meeting_id, m.project, m.title
                          FROM meeting_items i
                          JOIN meetings m ON m.id = i.meeting_id
                          JOIN memory_drafts d ON d.id = i.draft_id
                         WHERE m.project = ANY(%s) AND i.kind = 'action' AND d.status = 'confirmed'
                           AND i.due_on IS NOT NULL AND i.due_on <= %s
                         ORDER BY i.due_on LIMIT 200
                        """,
                        (writable, today + timedelta(days=ACTION_DUE_DAYS)),
                    ).fetchall()
                except Exception:  # noqa: BLE001 - meetings table optional on old schemas
                    rows = []
                for r in rows:
                    overdue = r["due_on"] < today
                    new.append({
                        "kind": "action_due", "project": r["project"],
                        "title": ("Overdue: " if overdue else "Due soon: ") + str(r["text"])[:140],
                        "body": f"Due {_iso(r['due_on'])}" + (f" · owner {r['owner']}" if r["owner"] else "")
                        + f" · meeting \"{r['title']}\"",
                        "href": f"/meetings/{r['meeting_id']}", "key": f"action_due:{r['id']}",
                        "payload": {"item_id": int(r["id"]), "due_on": _iso(r["due_on"])},
                    })
            if admin_of:
                for r in conn.execute(
                    "SELECT id, project, target_id, at FROM audit_log WHERE action = 'eval.regression' "
                    "AND project = ANY(%s) AND at >= %s ORDER BY id DESC LIMIT 50",
                    (admin_of, datetime.now(timezone.utc) - timedelta(days=EVAL_LOOKBACK_DAYS)),
                ).fetchall():
                    new.append({
                        "kind": "eval_regression", "project": r["project"],
                        "title": f"Eval regression in {r['project']}",
                        "body": "A scheduled eval run fell below the baseline. Details are on the Eval lab.",
                        "href": "/eval", "key": f"eval:{r['id']}",
                        "payload": {"run_id": r["target_id"]},
                    })
            created = 0
            for n_ in new:
                row = conn.execute(
                    """
                    INSERT INTO notifications (user_id, kind, title, body, href, project, dedupe_key, payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (user_id, dedupe_key) DO NOTHING RETURNING id
                    """,
                    (user.id, n_["kind"], n_["title"][:300], n_.get("body", "")[:1000], n_["href"],
                     n_["project"], n_["key"], json.dumps(n_.get("payload") or {})),
                ).fetchone()
                created += 1 if row else 0
            conn.commit()
        return created

    def list_notifications(self, user: User, *, unread_only: bool = False, limit: int = 50,
                           refresh: bool = True) -> list[dict[str, Any]]:
        if refresh:
            try:
                self.refresh_notifications(user)
            except Exception:  # noqa: BLE001 - listing must work even if a source query fails
                pass
        limit = max(1, min(int(limit or 50), _LIST_CAP))
        extra = " AND read_at IS NULL" if unread_only else ""
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = conn.execute(
                f"SELECT * FROM notifications WHERE user_id = %s{extra} ORDER BY created_at DESC, id DESC LIMIT %s",
                (user.id, limit),
            ).fetchall()
        return [
            {
                "id": int(r["id"]), "kind": r["kind"], "title": r["title"], "body": r["body"],
                "href": r["href"], "project": r["project"], "payload": r["payload"] or {},
                "read": r["read_at"] is not None, "read_at": _iso(r["read_at"]),
                "created_at": _iso(r["created_at"]),
            }
            for r in rows
        ]

    def unread_notification_count(self, user: User) -> int:
        with self.connect() as conn:  # type: ignore[attr-defined]
            row = conn.execute(
                "SELECT count(*) AS n FROM notifications WHERE user_id = %s AND read_at IS NULL", (user.id,)
            ).fetchone()
        return int(row["n"]) if row else 0

    def mark_notifications_read(self, user: User, notification_id: int | None = None) -> int:
        """Mark one (own) notification, or all of them, as read. Returns rows changed."""
        with self.connect() as conn:  # type: ignore[attr-defined]
            if notification_id is None:
                cur = conn.execute(
                    "UPDATE notifications SET read_at = %s WHERE user_id = %s AND read_at IS NULL",
                    (utc_now(), user.id),
                )
            else:
                exists = conn.execute(
                    "SELECT id FROM notifications WHERE id = %s AND user_id = %s",
                    (int(notification_id), user.id),
                ).fetchone()
                if exists is None:
                    raise KeyError(f"Notification {notification_id} not found")
                cur = conn.execute(
                    "UPDATE notifications SET read_at = COALESCE(read_at, %s) WHERE id = %s",
                    (utc_now(), int(notification_id)),
                )
            conn.commit()
            return int(cur.rowcount or 0)


def reset_refresh_cache() -> None:
    with _lock:
        _last_refresh.clear()


def validate_kind(kind: str) -> str:
    if kind and kind not in KINDS:
        raise ValidationError("unknown notification kind")
    return kind
