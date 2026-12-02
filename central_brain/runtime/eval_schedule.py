"""Weekly golden-question eval against the configured database, with a regression alert (2.2.0).

Runs inside the app process (one uvicorn worker) as a daemon thread, so it ships
with ``up -d --no-deps app`` and needs no extra container. Each slot runs once:
the last completed slot is kept in ``system_meta`` (key ``eval_weekly``) and a
Postgres advisory lock stops two processes running the same slot.

Alert: when any metric of a weekly run is below
its baseline, the run is marked as a regression. That writes a WARNING log line
starting with ``ALERT eval_regression``, an ``eval.regression`` audit row, and
sets ``centralbrain_eval_regression{project=...} 1`` on /metrics. Nothing pages a
third party.

Configuration (environment):

- ``CENTRALBRAIN_EVAL_SCHEDULE``  ``mon 03:00`` (weekday HH:MM), ``off`` disables
- ``CENTRALBRAIN_EVAL_TZ``        ``Asia/Dhaka`` (IANA name or fixed offset ``+06:00``)
- ``CENTRALBRAIN_EVAL_PROJECTS``  comma list; empty = every project with questions
- ``CENTRALBRAIN_EVAL_BASELINE``  ``recall@5=0.727,recall@10=1.0,mrr=0.69,idk_accuracy=0.9``
- ``CENTRALBRAIN_EVAL_CATCHUP_HOURS``  24: a slot missed while the app was down
  still runs if the app is back within this window
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any

from central_brain.runtime import metrics

if TYPE_CHECKING:
    from central_brain.db.database import Database

logger = logging.getLogger("central_brain.eval_schedule")

META_KEY = "eval_weekly"
LOCK_KEY = 0x43425F4556414C  # "CB_EVAL"
DEFAULT_SCHEDULE = "mon 03:00"
DEFAULT_TZ = "Asia/Dhaka"
DEFAULT_BASELINE = "recall@5=0.727,recall@10=1.0,mrr=0.69,idk_accuracy=0.9"
EXPORTED_METRICS = (
    "recall@5",
    "recall@10",
    "mrr",
    "idk_accuracy",
    "false_abstain_rate",
    "latency_ms_p95",
    "questions",
)
_EPS = 1e-6
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_FIXED_ZONES = {"asia/dhaka": 6 * 60, "utc": 0, "etc/utc": 0}


class ScheduleError(ValueError):
    pass


def parse_schedule(spec: str | None) -> tuple[int, int, int] | None:
    """'mon 03:00' -> (0, 3, 0); 'off' / '' -> None."""
    raw = (spec if spec is not None else DEFAULT_SCHEDULE).strip().lower()
    if raw in ("", "off", "0", "false", "no", "none", "disabled"):
        return None
    m = re.fullmatch(r"([a-z]{3})[a-z]*\s+(\d{1,2}):(\d{2})", raw)
    if not m or m.group(1) not in _DAYS:
        raise ScheduleError(f"bad CENTRALBRAIN_EVAL_SCHEDULE {spec!r} (use e.g. 'mon 03:00' or 'off')")
    hour, minute = int(m.group(2)), int(m.group(3))
    if hour > 23 or minute > 59:
        raise ScheduleError(f"bad time in CENTRALBRAIN_EVAL_SCHEDULE {spec!r}")
    return _DAYS.index(m.group(1)), hour, minute


def parse_tz(spec: str | None) -> tzinfo:
    raw = (spec or DEFAULT_TZ).strip()
    m = re.fullmatch(r"(?:UTC)?([+-])(\d{1,2}):?(\d{2})?", raw, flags=re.IGNORECASE)
    if m:
        mins = int(m.group(2)) * 60 + int(m.group(3) or 0)
        return timezone(timedelta(minutes=mins if m.group(1) == "+" else -mins))
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(raw)
    except Exception:  # noqa: BLE001 - slim images may lack tzdata
        if raw.lower() in _FIXED_ZONES:
            return timezone(timedelta(minutes=_FIXED_ZONES[raw.lower()]), raw)
        raise ScheduleError(f"unknown CENTRALBRAIN_EVAL_TZ {spec!r}; use an offset like +06:00") from None


def last_slot(now: datetime, sched: tuple[int, int, int], tz: tzinfo) -> datetime:
    """Most recent scheduled instant <= now (returned in UTC)."""
    weekday, hour, minute = sched
    local = now.astimezone(tz)
    cand = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    cand -= timedelta(days=(cand.weekday() - weekday) % 7)
    if cand > local:
        cand -= timedelta(days=7)
    return cand.astimezone(timezone.utc)


def next_slot(now: datetime, sched: tuple[int, int, int], tz: tzinfo) -> datetime:
    return last_slot(now, sched, tz) + timedelta(days=7)


def parse_baseline(spec: str | None) -> dict[str, float]:
    from central_brain.intelligence.eval_lab import parse_thresholds

    raw = spec if spec is not None else os.environ.get("CENTRALBRAIN_EVAL_BASELINE", "")
    raw = (raw or "").strip() or DEFAULT_BASELINE
    return parse_thresholds([p.strip() for p in raw.split(",") if p.strip()])


def regressions(metrics_: dict[str, Any], baseline: dict[str, float]) -> list[str]:
    out: list[str] = []
    for key, minimum in baseline.items():
        val = metrics_.get(key)
        if val is None:
            continue  # e.g. idk_accuracy when a project has no negative questions
        if float(val) + _EPS < float(minimum):
            out.append(f"{key}={float(val):.4f} < baseline {minimum}")
    return out


def _projects(db: Database) -> list[str]:
    wanted = [
        p.strip() for p in (os.environ.get("CENTRALBRAIN_EVAL_PROJECTS") or "").split(",") if p.strip()
    ]
    with db.connect() as conn:
        rows: list[Any] = list(
            conn.execute("SELECT DISTINCT project FROM eval_questions ORDER BY project").fetchall()
        )
    have = [str(r["project"]) for r in rows]
    return [p for p in have if p in wanted] if wanted else have


def _one(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> Any:
    return conn.execute(sql, params).fetchone()


def _meta_get(db: Database) -> dict[str, Any]:
    with db.connect() as conn:
        exists = _one(conn, "SELECT to_regclass('public.system_meta') AS t")
        if not exists or not exists["t"]:
            return {}
        row = _one(conn, "SELECT value FROM system_meta WHERE key = %s", (META_KEY,))
    if row is None:
        return {}
    val = row["value"]
    return json.loads(val) if isinstance(val, str) else dict(val or {})


def _meta_put(db: Database, value: dict[str, Any]) -> None:
    with db.connect() as conn:
        exists = _one(conn, "SELECT to_regclass('public.system_meta') AS t")
        if not exists or not exists["t"]:
            return
        conn.execute(
            """
            INSERT INTO system_meta (key, value, updated_at) VALUES (%s, %s::jsonb, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (META_KEY, json.dumps(value)),
        )
        conn.commit()


def status(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """Schedule + last weekly results, for the eval page and the admin CLI."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {"schedule": None, "timezone": None, "next_run": None, "baseline": {}}
    try:
        sched = parse_schedule(os.environ.get("CENTRALBRAIN_EVAL_SCHEDULE"))
        tz = parse_tz(os.environ.get("CENTRALBRAIN_EVAL_TZ"))
        out["baseline"] = parse_baseline(None)
        if sched is not None:
            out["schedule"] = f"{_DAYS[sched[0]]} {sched[1]:02d}:{sched[2]:02d}"
            out["timezone"] = str(os.environ.get("CENTRALBRAIN_EVAL_TZ") or DEFAULT_TZ)
            out["next_run"] = next_slot(now, sched, tz).astimezone(tz).isoformat()
    except ScheduleError as exc:
        out["error"] = str(exc)
    try:
        out["state"] = _meta_get(db)
    except Exception:  # noqa: BLE001
        out["state"] = {}
    return out


def refresh_gauges(db: Database) -> None:
    """Export the latest weekly run per project on /metrics (call at start and after runs)."""
    try:
        baseline = parse_baseline(None)
    except Exception:  # noqa: BLE001
        baseline = {}
    for key, val in baseline.items():
        metrics.set_gauge("centralbrain_eval_baseline", float(val), metric=key)
    try:
        with db.connect() as conn:
            rows: list[Any] = conn.execute(
                """
                SELECT DISTINCT ON (project) project, id, metrics, created_at
                FROM eval_runs
                WHERE config->>'trigger' = 'weekly'
                ORDER BY project, id DESC
                """
            ).fetchall()
    except Exception:  # noqa: BLE001
        return
    for r in rows:
        m = r["metrics"]
        m = json.loads(m) if isinstance(m, str) else dict(m or {})
        project = str(r["project"])
        for key in EXPORTED_METRICS:
            if m.get(key) is not None:
                metrics.set_gauge("centralbrain_eval_metric", float(m[key]), project=project, metric=key)
        fails = regressions(m, baseline)
        metrics.set_gauge("centralbrain_eval_regression", 1.0 if fails else 0.0, project=project)
        metrics.set_gauge("centralbrain_eval_last_run_id", float(r["id"]), project=project)
        try:
            ts = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00")).timestamp()
            metrics.set_gauge("centralbrain_eval_last_run_timestamp_seconds", ts, project=project)
        except ValueError:
            pass


def run_weekly(
    db: Database, *, trigger: str = "weekly", slot: datetime | None = None
) -> dict[str, Any]:
    """Run the golden set for every eval project, store eval_runs, and alert on regression."""
    from central_brain.intelligence.eval_lab import run_eval

    baseline = parse_baseline(None)
    started = datetime.now(timezone.utc)
    results: dict[str, Any] = {}
    for project in _projects(db):
        try:
            from central_brain.intelligence.ranking import ranker_name

            out = run_eval(db, project, ranker=ranker_name(), mode="hybrid", persist=True, trigger="weekly")
        except Exception as exc:  # noqa: BLE001 - one project must not stop the rest
            logger.error("ALERT eval_error project=%s error=%s", project, type(exc).__name__)
            results[project] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            metrics.incr("centralbrain_eval_errors_total", project=project)
            continue
        m = out["metrics"]
        fails = regressions(m, baseline)
        results[project] = {
            "run_id": out["run_id"],
            "regression": bool(fails),
            "failures": fails,
            "metrics": {k: m.get(k) for k in EXPORTED_METRICS},
        }
        if fails:
            logger.warning(
                "ALERT eval_regression project=%s run_id=%s %s", project, out["run_id"], "; ".join(fails)
            )
            try:
                db.write_audit(
                    action="eval.regression",
                    project=project,
                    target_type="eval_run",
                    target_id=str(out["run_id"]),
                    detail={"failures": fails, "trigger": trigger},
                )
            except Exception:  # noqa: BLE001
                logger.debug("audit write failed", exc_info=True)
        else:
            logger.info("eval weekly ok project=%s run_id=%s", project, out["run_id"])
    state = _meta_get(db)
    state.update(
        {
            "last_run_at": started.isoformat(),
            "last_trigger": trigger,
            "results": results,
        }
    )
    if slot is not None:
        state["last_slot"] = slot.isoformat()
    _meta_put(db, state)
    refresh_gauges(db)
    return state


class WeeklyEvalScheduler:
    def __init__(self, db: Database, *, check_seconds: float = 60.0) -> None:
        self.db = db
        self.check_seconds = check_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def due_slot(self, now: datetime | None = None) -> datetime | None:
        sched = parse_schedule(os.environ.get("CENTRALBRAIN_EVAL_SCHEDULE"))
        if sched is None:
            return None
        tz = parse_tz(os.environ.get("CENTRALBRAIN_EVAL_TZ"))
        now = now or datetime.now(timezone.utc)
        slot = last_slot(now, sched, tz)
        try:
            hours = float(os.environ.get("CENTRALBRAIN_EVAL_CATCHUP_HOURS") or 24)
        except ValueError:
            hours = 24.0
        if now - slot > timedelta(hours=hours):
            return None
        done = _meta_get(self.db).get("last_slot")
        if done:
            try:
                if datetime.fromisoformat(str(done)) >= slot:
                    return None
            except ValueError:
                pass
        return slot

    def tick(self, now: datetime | None = None) -> dict[str, Any] | None:
        slot = self.due_slot(now)
        if slot is None:
            return None
        with self.db.connect() as conn:
            got = _one(conn, "SELECT pg_try_advisory_lock(%s) AS ok", (LOCK_KEY,))["ok"]
            if not got:
                return None
            try:
                if self.due_slot(now) is None:  # another process finished it meanwhile
                    return None
                return run_weekly(self.db, trigger="weekly", slot=slot)
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - keep the scheduler alive
                logger.error("eval scheduler tick failed: %s", type(exc).__name__)
                metrics.incr("centralbrain_eval_errors_total", project="_scheduler")
            self._stop.wait(self.check_seconds)

    def start(self) -> bool:
        try:
            sched = parse_schedule(os.environ.get("CENTRALBRAIN_EVAL_SCHEDULE"))
            parse_tz(os.environ.get("CENTRALBRAIN_EVAL_TZ"))
        except ScheduleError as exc:
            logger.error("eval scheduler disabled: %s", exc)
            metrics.set_gauge("centralbrain_eval_scheduler_enabled", 0.0)
            return False
        refresh_gauges(self.db)
        if sched is None:
            metrics.set_gauge("centralbrain_eval_scheduler_enabled", 0.0)
            return False
        metrics.set_gauge("centralbrain_eval_scheduler_enabled", 1.0)
        self._thread = threading.Thread(target=self._loop, name="centralbrain-eval-weekly", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
