"""Ingest a code-graph payload file into a space, inside the app container (no token needed).

    python -m central_brain.code_graph.ingest_file payload.json --space Acme --source acme-web --actor admin

The actor must be an existing person with write on the space. Prints counts only.
"""

from __future__ import annotations

import argparse
import json
import sys

from central_brain.db.database import Database


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("payload")
    ap.add_argument("--space", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--actor", required=True, help="username of a person with write on the space")
    ap.add_argument("--root-label", default="")
    args = ap.parse_args(argv)
    db = Database(bootstrap=False)
    actor = db.get_user_by_username(args.actor)
    if actor is None or actor.is_service:
        print("actor must be an existing person", file=sys.stderr)
        return 2
    with open(args.payload, encoding="utf-8") as fh:
        payload = json.load(fh)
    res = db.code_ingest(args.space, args.source, payload, actor=actor, trigger="cli", root_label=args.root_label)
    print("CODE_INGEST " + json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
