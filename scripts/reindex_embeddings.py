#!/usr/bin/env python3
"""Reindex memory embeddings (Ollama / fastembed → pgvector).

Usage:
  set
  python scripts/reindex_embeddings.py
  python scripts/reindex_embeddings.py --force
  python scripts/reindex_embeddings.py --batch-size 25
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from central_brain.db.database import Database, default_database_url
from central_brain.embeddings.service import get_embedding_service


def reindex(*, force: bool, batch_size: int, dsn: str | None) -> int:
    url = dsn or default_database_url()
    svc = get_embedding_service()
    db = Database(url, bootstrap=False, embedding_service=svc)

    ids = db.embedding_pending_ids(force=force)
    total = len(ids)
    print(f"Model={svc.model_name} dim={svc.dimension} version={svc.version}")
    print(f"Memories to (re)index: {total} (force={force})")
    if total == 0:
        return 0

    done = 0
    failed = 0
    for i in range(0, total, batch_size):
        batch = ids[i : i + batch_size]
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, content FROM memories WHERE id = ANY(%s)",
                (batch,),
            ).fetchall()
            by_id = {int(r["id"]): r["content"] for r in rows}
            for mid in batch:
                content = by_id.get(mid)
                if content is None:
                    continue
                try:
                    db._apply_embedding(conn, mid, content, force=True)
                    # Check status
                    st = conn.execute(
                        "SELECT embedding_status FROM memories WHERE id = %s",
                        (mid,),
                    ).fetchone()
                    if st and st["embedding_status"] == "ready":
                        done += 1
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    print(f"  id={mid} error: {exc}")
            conn.commit()
        print(f"  progress {min(i + batch_size, total)}/{total}")

    print(f"Done. ready≈{done} failed≈{failed}")
    return 0 if failed == 0 else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Reindex memory embeddings")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate embeddings for all memories",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=32,
        help="Commit every N memories (default 32)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override CENTRALBRAIN_DATABASE_URL",
    )
    args = parser.parse_args()
    raise SystemExit(
        reindex(
            force=args.force,
            batch_size=max(1, args.batch_size),
            dsn=args.database_url,
        )
    )


if __name__ == "__main__":
    main()
