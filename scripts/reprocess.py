#!/usr/bin/env python3
"""Reprocess existing memories into the 2.0 claim model (foreground, same runner as the UI).

Usage:
  set
  python scripts/reprocess.py --project Acme --dry-run
  python scripts/reprocess.py --project Acme --steps backfill,conflicts
  python scripts/reprocess.py --all --steps backfill,embeddings,conflicts,quality
  python scripts/reprocess.py --resume 12
  python scripts/reprocess.py --list

Steps (run in this order): backfill, embeddings, llm_enrich, conflicts, quality.
Default steps: backfill, embeddings, conflicts. Exit code 1 when the job fails / has
per-memory failures, 2 on errors.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from central_brain.db.database import Database, default_database_url
from central_brain.intelligence import reprocess
from central_brain.models import ValidationError


def _progress(p: dict) -> None:
    total = p.get("total") or 0
    pct = (100.0 * p["processed"] / total) if total else 100.0
    print(
        f"  [{p['step']}] {p['processed']}/{total} ({pct:.0f}%) "
        f"changed={p['changed']} skipped={p['skipped']} failed={p['failed']}",
        flush=True,
    )


def _print_job(job: dict) -> None:
    print(
        f"Job #{job['id']} project={job['project']} status={job['status']} "
        f"dry_run={job['dry_run']} processed={job['processed']}/{job['total']} "
        f"changed={job['changed']} skipped={job['skipped']} failed={job['failed']}"
    )
    for step, s in (job.get("summary") or {}).items():
        line = (
            f"  {step:<11} processed={s['processed']} changed={s['changed']} "
            f"skipped={s['skipped']} failed={s['failed']}"
        )
        if s.get("note"):
            line += f"  ({s['note']})"
        print(line)
        for e in s.get("errors") or []:
            print(f"      #{e['memory_id']}: {e['error']}")
    if job.get("error"):
        print(f"  error: {job['error']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Reprocess CentralBrain data (2.0 claims)")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--project")
    target.add_argument("--all", action="store_true", help="All projects")
    target.add_argument("--resume", type=int, metavar="JOB_ID", help="Resume a failed/interrupted job")
    target.add_argument("--list", action="store_true", help="List recent jobs")
    parser.add_argument("--steps", default="", help="Comma list; default backfill,embeddings,conflicts")
    parser.add_argument("--dry-run", action="store_true", help="Count changes, write nothing")
    parser.add_argument("--json", action="store_true", help="Print final job JSON")
    parser.add_argument("--database-url", default=None)
    args = parser.parse_args()

    try:
        db = Database(args.database_url or default_database_url(), bootstrap=False)
        if args.list:
            for job in reprocess.list_jobs(db, limit=20):
                _print_job(job)
            return
        if args.resume:
            reprocess.prepare_resume(db, args.resume)
            job = reprocess.run_job(db, args.resume, on_progress=_progress)
        else:
            project = "" if args.all else args.project
            job = reprocess.submit(
                db,
                project,
                args.steps or None,
                dry_run=args.dry_run,
                background=False,
                on_progress=_progress,
            )
    except (ValidationError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)

    if args.json:
        print(json.dumps(job, indent=2))
    else:
        _print_job(job)
    if job["status"] != "done" or job["failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
