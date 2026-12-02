"""Search latency on a larger throwaway fixture (fake embeddings).

Measurement for the Phase 5 ANN decision, not a flaky SLO gate.
"""

from __future__ import annotations

import time


def test_search_latency_larger_fixture(db) -> None:
    n = 200
    for i in range(n):
        db.save(
            "Acme",
            "architecture",
            f"Latency fixture memory {i} about payments inventory and ASP.NET MVC",
            importance=3,
        )
    t0 = time.perf_counter()
    hits = db.search("inventory payments MVC", project="Acme", mode="hybrid", limit=10)
    hybrid_ms = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    db.search("inventory payments MVC", project="Acme", mode="hybrid", limit=10)
    hybrid_warm_ms = (time.perf_counter() - t0) * 1000
    print(f"PHASE5_LATENCY n={n} hybrid_ms={hybrid_ms:.1f} hybrid_warm_ms={hybrid_warm_ms:.1f} hits={len(hits)}")
    assert len(hits) >= 1
    # Exact search over a few hundred 768-d vectors with fake embeddings is far under 2s.
    assert hybrid_ms < 2000
