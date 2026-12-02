#!/usr/bin/env python3
"""Run the retrieval eval lab for a project (golden questions → metrics).

Usage:
  set
  python scripts/run_eval.py --project Acme
  python scripts/run_eval.py --project Acme --ranker both
  python scripts/run_eval.py --project Acme --ranker rrf --fail-under recall5=0.7 --fail-under mrr=0.5

Exit code 1 when any --fail-under threshold is not met (CI gate), 2 on errors.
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
from central_brain.intelligence.eval_lab import check_thresholds, parse_thresholds, run_eval
from central_brain.models import ValidationError

SUMMARY_KEYS = (
    "questions",
    "recall@1",
    "recall@3",
    "recall@5",
    "recall@10",
    "precision@5",
    "mrr",
    "citation_coverage",
    "idk_accuracy",
    "latency_ms_p50",
    "latency_ms_p95",
    "duplicate_rate",
    "contradiction_rate",
    "stale_rate",
    "auto_save_precision",
)


def _print_table(runs: dict[str, dict]) -> None:
    names = list(runs)
    print(f"{'metric':<22}" + "".join(f"{n:>12}" for n in names))
    for key in SUMMARY_KEYS:
        row = f"{key:<22}"
        for n in names:
            val = runs[n]["metrics"].get(key)
            row += f"{'-' if val is None else val:>12}"
        print(row)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the CentralBrain eval lab")
    parser.add_argument("--project", required=True)
    parser.add_argument("--ranker", default="rrf", choices=["rrf", "legacy", "both"])
    parser.add_argument("--mode", default="hybrid", choices=["hybrid", "keyword", "semantic"])
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument(
        "--fail-under",
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help="e.g. recall5=0.7 (repeatable); checked against the rrf run (or the only run)",
    )
    parser.add_argument("--no-persist", action="store_true", help="Do not store eval_runs rows")
    parser.add_argument("--json", action="store_true", help="Print full JSON")
    parser.add_argument("--database-url", default=None)
    args = parser.parse_args()

    try:
        thresholds = parse_thresholds(args.fail_under)
        db = Database(args.database_url or default_database_url(), bootstrap=False)
        rankers = ["rrf", "legacy"] if args.ranker == "both" else [args.ranker]
        runs = {
            r: run_eval(db, args.project, ranker=r, mode=args.mode, k=args.k, persist=not args.no_persist)
            for r in rankers
        }
    except (ValidationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)

    if args.json:
        print(json.dumps(runs, indent=2))
    else:
        _print_table(runs)

    gate = runs.get("rrf") or next(iter(runs.values()))
    fails = check_thresholds(gate["metrics"], thresholds)
    if fails:
        print("FAIL: " + "; ".join(fails), file=sys.stderr)
        raise SystemExit(1)
    if thresholds:
        print("PASS")


if __name__ == "__main__":
    main()
