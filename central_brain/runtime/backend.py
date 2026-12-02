"""Redis-or-in-process store for rate limits, short cache, and job signals.

Postgres remains the system of record. This store must never hold raw
memory text, embeddings, or bearer tokens. The app boots with the
in-process fallback when Redis is unset or unreachable.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

try:
    import redis as redis_lib
except ImportError:  # pragma: no cover
    redis_lib = None  # type: ignore[assignment]


class InProcessStore:
    """Thread-safe in-memory fallback (one process only)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, tuple[Any, float | None]] = {}

    def _purge_locked(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._data.items() if exp is not None and exp <= now]
        for k in expired:
            self._data.pop(k, None)

    def get(self, key: str) -> Any | None:
        now = time.time()
        with self._lock:
            self._purge_locked(now)
            item = self._data.get(key)
            if item is None:
                return None
            value, exp = item
            if exp is not None and exp <= now:
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any, ttl_sec: int | None = None) -> None:
        exp = (time.time() + ttl_sec) if ttl_sec else None
        with self._lock:
            self._data[key] = (value, exp)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def incr(self, key: str, ttl_sec: int) -> int:
        now = time.time()
        with self._lock:
            self._purge_locked(now)
            item = self._data.get(key)
            if item is None or (item[1] is not None and item[1] <= now):
                self._data[key] = (1, now + ttl_sec)
                return 1
            value, exp = item
            n = int(value) + 1
            self._data[key] = (n, exp)
            return n


class RuntimeStore:
    """Prefer Redis when the URL is set and reachable; otherwise in-process."""

    def __init__(self, redis_url: str = "", connect_timeout: float = 0.5) -> None:
        self.redis_url = (redis_url or "").strip()
        self.connect_timeout = connect_timeout
        self.memory = InProcessStore()
        self._client: Any = None
        self._using_redis = False
        self._fallback_reason = "redis_unset" if not self.redis_url else "not_tried"
        if self.redis_url:
            self._try_connect()

    @property
    def using_redis(self) -> bool:
        return self._using_redis

    @property
    def fallback_reason(self) -> str:
        return "" if self._using_redis else self._fallback_reason

    def _try_connect(self) -> bool:
        if not self.redis_url:
            self._using_redis = False
            self._fallback_reason = "redis_unset"
            return False
        if redis_lib is None:
            self._using_redis = False
            self._fallback_reason = "redis_package_missing"
            return False
        try:
            client = redis_lib.Redis.from_url(
                self.redis_url,
                socket_connect_timeout=self.connect_timeout,
                socket_timeout=self.connect_timeout,
                decode_responses=True,
            )
            client.ping()
            self._client = client
            self._using_redis = True
            self._fallback_reason = ""
            return True
        except Exception:
            self._client = None
            self._using_redis = False
            self._fallback_reason = "redis_unreachable"
            return False

    def _drop_redis(self, reason: str = "redis_unreachable") -> None:
        self._client = None
        self._using_redis = False
        self._fallback_reason = reason

    def get(self, key: str) -> Any | None:
        if self._using_redis and self._client is not None:
            try:
                raw = self._client.get(key)
                if raw is None:
                    return None
                return json.loads(raw)
            except Exception:
                self._drop_redis()
        return self.memory.get(key)

    def set(self, key: str, value: Any, ttl_sec: int | None = None) -> None:
        payload = json.dumps(value, default=str)
        if self._using_redis and self._client is not None:
            try:
                if ttl_sec:
                    self._client.setex(key, int(ttl_sec), payload)
                else:
                    self._client.set(key, payload)
                return
            except Exception:
                self._drop_redis()
        self.memory.set(key, value, ttl_sec)

    def delete(self, key: str) -> None:
        if self._using_redis and self._client is not None:
            try:
                self._client.delete(key)
            except Exception:
                self._drop_redis()
        self.memory.delete(key)

    def incr(self, key: str, ttl_sec: int) -> int:
        if self._using_redis and self._client is not None:
            try:
                pipe = self._client.pipeline()
                pipe.incr(key)
                pipe.expire(key, int(ttl_sec), nx=True)
                n, _ = pipe.execute()
                return int(n)
            except Exception:
                self._drop_redis()
        return self.memory.incr(key, ttl_sec)


_store: RuntimeStore | None = None
_store_lock = threading.Lock()


def configure_runtime_store(redis_url: str = "") -> RuntimeStore:
    global _store
    with _store_lock:
        _store = RuntimeStore(redis_url=redis_url)
        return _store


def get_runtime_store() -> RuntimeStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = RuntimeStore("")
    return _store
