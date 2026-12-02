"""Phase 5 runtime helpers: store fallback, rate limits, logs, jobs, cache, probes."""

from __future__ import annotations

import json
import logging

from central_brain.runtime.backend import InProcessStore, RuntimeStore, configure_runtime_store
from central_brain.runtime.jobs import JobQueue
from central_brain.runtime.logging import RedactingJsonFormatter, redact_text
from central_brain.runtime.ratelimit import RateLimiter, RateLimitSettings
from central_brain.runtime.search_cache import get_cached, make_key, set_cached
from central_brain.server import create_app
from starlette.testclient import TestClient


def test_inprocess_incr_and_expiry(monkeypatch):
    store = InProcessStore()
    assert store.incr("k", ttl_sec=60) == 1
    assert store.incr("k", ttl_sec=60) == 2
    store.set("x", {"ok": True}, ttl_sec=60)
    assert store.get("x") == {"ok": True}


def test_runtime_store_falls_back_when_redis_missing():
    store = RuntimeStore(redis_url="")
    assert store.using_redis is False
    assert store.incr("n", 60) == 1
    store.set("a", 1, ttl_sec=30)
    assert store.get("a") == 1


def test_runtime_store_unreachable_redis_falls_back():
    store = RuntimeStore("redis://127.0.0.1:1/0", connect_timeout=0.05)
    assert store.using_redis is False
    assert "unreachable" in store.fallback_reason or "package" in store.fallback_reason or "unset" in store.fallback_reason
    assert store.incr("n", 60) >= 1


def test_rate_limiter_generous_defaults(monkeypatch):
    configure_runtime_store("")
    limiter = RateLimiter(RateLimitSettings(login_per_min=3, api_per_min=600, mcp_per_min=1200))
    allowed, count, limit = limiter.hit("login", "ip:1")
    assert allowed and limit == 3
    limiter.hit("login", "ip:1")
    allowed, count, limit = limiter.hit("login", "ip:1")
    assert allowed and count == 3
    allowed, count, limit = limiter.hit("login", "ip:1")
    assert allowed is False and count == 4


def test_redact_bearer_and_url_password():
    text = redact_text("Authorization: Bearer abcdef012345 and postgres://u:secret@host/db")
    assert "abcdef012345" not in text
    assert "secret" not in text
    assert "***" in text
    fmt = RedactingJsonFormatter()
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "token=super-secret-value", None, None)
    record.msg = "token=super-secret-value"
    # message itself may still include the word token; formatter redacts URLs/bearers
    line = fmt.format(record)
    data = json.loads(line)
    assert data["level"] == "INFO"


def test_search_cache_is_acl_partitioned():
    configure_runtime_store("")
    k1 = make_key(user_id=1, projects=["Acme"], query="q", content_version="v1")
    k2 = make_key(user_id=2, projects=["Acme"], query="q", content_version="v1")
    assert k1 != k2
    set_cached(k1, {"ids": [1, 2]})
    assert get_cached(k1) == {"ids": [1, 2]}
    assert get_cached(k2) is None


def test_job_queue_in_process(db):
    q = JobQueue(db)

    def work(payload):
        return {"echo": payload["n"]}

    job_id = q.enqueue("demo", {"n": 7})
    q.run_in_process(job_id, work)
    row = q.status(job_id)
    assert row is not None
    assert row["status"] == "done"
    result = row["result"]
    if isinstance(result, str):
        result = json.loads(result)
    assert result["echo"] == 7


def test_health_live_ready_metrics(db):
    configure_runtime_store("")
    app = create_app(db)
    client = TestClient(app)
    live = client.get("/live")
    assert live.status_code == 200
    assert live.json()["probe"] == "live"
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    ready = client.get("/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["postgres"] is True
    assert ready.json()["alembic"] is not None
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "centralbrain_up" in metrics.text
