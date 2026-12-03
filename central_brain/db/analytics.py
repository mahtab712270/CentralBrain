"""Admin analytics (Wave B 4.5.0). Aggregates only: no question text, emails or snippets.

Built from existing tables (``memory_search_logs``, ``memory_llm_usage_logs``,
``eval_runs``); no new schema. A search with ``hit_count = 0`` is an abstention
("I don't know"), because the search log records only confident answers.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from central_brain.models import ForbiddenError, User

GAP_MIN_SEARCHES = 3
GAP_MIN_USERS = 2
_WORD = re.compile(r"[a-z\u0980-\u09ff][a-z0-9\u0980-\u09ff-]{2,30}")
_STOP = frozenset(
    "the and for how what when where who why which can does did are was were with from this that have has "
    "had you your our their into about should would could will not but any all is it to of in on at by an "
    "do we us me my get set use using there here been being than then also just like make made "
    "email phone card nid passport iban redacted".split()
)


def _pct(values: list[int], q: float) -> int:
    if not values:
        return 0
    v = sorted(values)
    return int(v[min(len(v) - 1, int(round(q * (len(v) - 1))))])


def _gap_terms(rows: list[dict[str, Any]], limit: int = 15) -> list[dict[str, Any]]:
    """Coarse unanswered topics: single words that appear in at least GAP_MIN_SEARCHES
    abstained searches from at least GAP_MIN_USERS different logins. Emails, numbers,
    tokens and anything the PII scrubber flags are dropped, and no full question is shown."""
    from central_brain.capabilities.connectors.scrub import looks_secret, redact_pii

    searches: Counter[str] = Counter()
    users: dict[str, set[int]] = defaultdict(set)
    for r in rows:
        q = str(r.get("query") or "").lower()
        masked, _pii = redact_pii(q)
        words = {w for w in _WORD.findall(masked) if w not in _STOP and not any(c.isdigit() for c in w)}
        for w in words:
            if looks_secret(w):
                continue
            searches[w] += 1
            users[w].add(int(r.get("user_id") or 0))
    out = [
        {"topic": w, "searches": n, "people": len(users[w])}
        for w, n in searches.most_common()
        if n >= GAP_MIN_SEARCHES and len(users[w] - {0}) >= GAP_MIN_USERS
    ]
    return out[:limit]


class AnalyticsMixin:
    def analytics_summary(self, user: User, *, days: int = 30) -> dict[str, Any]:
        if not user.is_org_admin:
            raise ForbiddenError("Forbidden: analytics are for org admins")
        days = max(1, min(int(days or 30), 365))
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.connect() as conn:  # type: ignore[attr-defined]
            rows = [dict(r) for r in conn.execute(
                "SELECT project, query, hit_count, latency_ms, user_id, source, error, created_at "
                "FROM memory_search_logs WHERE created_at >= %s ORDER BY id DESC LIMIT 200000",
                (since,),
            ).fetchall()]
            names = {int(r["id"]): (str(r["username"]), str(r["role"])) for r in conn.execute(
                "SELECT id, username, role FROM users").fetchall()}
            llm = [dict(r) for r in conn.execute(
                "SELECT purpose, count(*) AS calls, COALESCE(sum(total_tokens), 0) AS tokens, "
                "sum(CASE WHEN ok THEN 0 ELSE 1 END) AS failures FROM memory_llm_usage_logs "
                "WHERE created_at >= %s GROUP BY purpose ORDER BY calls DESC",
                (since,),
            ).fetchall()]
            evals = [dict(r) for r in conn.execute(
                "SELECT DISTINCT ON (project) project, created_at, metrics FROM eval_runs "
                "ORDER BY project, created_at DESC"
            ).fetchall()]
        ok = [r for r in rows if not r.get("error")]
        abstained = [r for r in ok if int(r.get("hit_count") or 0) == 0]

        def bucket(key_fn) -> list[dict[str, Any]]:
            agg: dict[Any, list[dict[str, Any]]] = defaultdict(list)
            for r in ok:
                agg[key_fn(r)].append(r)
            res = []
            for k, items in agg.items():
                idk = sum(1 for r in items if int(r.get("hit_count") or 0) == 0)
                res.append({"key": k, "searches": len(items), "abstained": idk,
                            "abstain_rate": round(idk / len(items), 3) if items else 0.0})
            return sorted(res, key=lambda x: -x["searches"])

        per_user = []
        for b in bucket(lambda r: int(r.get("user_id") or 0)):
            uname, role = names.get(int(b["key"]), ("(system)" if not b["key"] else "(deleted)", ""))
            if role == "service":
                uname = f"{uname} (bot)"
            per_user.append({**b, "key": uname})
        per_day: Counter[str] = Counter(str(r.get("created_at") or "")[:10] for r in ok)
        latencies = [int(r.get("latency_ms") or 0) for r in ok]
        return {
            "days": days,
            "since": since,
            "searches": len(ok),
            "errors": len(rows) - len(ok),
            "abstained": len(abstained),
            "abstain_rate": round(len(abstained) / len(ok), 3) if ok else 0.0,
            "people": len({int(r.get("user_id") or 0) for r in ok} - {0}),
            "latency_ms_p50": _pct(latencies, 0.5),
            "latency_ms_p95": _pct(latencies, 0.95),
            "by_source": bucket(lambda r: str(r.get("source") or "unknown")),
            "by_project": [{**b, "key": b["key"] or "(all spaces)"} for b in bucket(lambda r: str(r.get("project") or ""))],
            "by_user": per_user,
            "per_day": [{"day": d, "searches": n} for d, n in sorted(per_day.items())],
            "gaps": _gap_terms(abstained),
            "llm": [{"purpose": r["purpose"], "calls": int(r["calls"]), "tokens": int(r["tokens"]),
                     "failures": int(r["failures"] or 0)} for r in llm],
            "eval": [{"project": e["project"], "at": str(e["created_at"]),
                      **{k: (e["metrics"] or {}).get(k) for k in ("recall@5", "recall@10", "mrr", "idk_accuracy")}}
                     for e in evals],
        }
