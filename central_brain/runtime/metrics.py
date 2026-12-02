"""In-process RED-style metrics, exported as Prometheus text at /metrics."""

from __future__ import annotations

import threading
import time
from collections import defaultdict

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_start = time.time()


def _key(name: str, labels: dict[str, str] | None = None) -> tuple[str, tuple[tuple[str, str], ...]]:
    items = tuple(sorted((labels or {}).items()))
    return (name, items)


def incr(name: str, amount: float = 1.0, **labels: str) -> None:
    with _lock:
        _counters[_key(name, labels)] += amount


def set_gauge(name: str, value: float, **labels: str) -> None:
    with _lock:
        _counters[_key(name, labels)] = value


def observe_seconds(name: str, seconds: float, **labels: str) -> None:
    incr(name + "_count", 1, **labels)
    incr(name + "_sum", seconds, **labels)


def snapshot() -> list[tuple[str, dict[str, str], float]]:
    with _lock:
        out = []
        for (name, items), value in _counters.items():
            out.append((name, dict(items), value))
        return out


def render_prometheus() -> str:
    from central_brain.runtime.backend import get_runtime_store

    store = get_runtime_store()
    set_gauge("centralbrain_redis_up", 1.0 if store.using_redis else 0.0)
    set_gauge("centralbrain_runtime_fallback", 0.0 if store.using_redis else 1.0)
    set_gauge("centralbrain_up", 1.0)
    set_gauge("centralbrain_process_uptime_seconds", time.time() - _start)

    lines = [
        "# HELP centralbrain_up 1 if the process is up.",
        "# TYPE centralbrain_up gauge",
    ]
    groups: dict[str, list[tuple[dict[str, str], float]]] = defaultdict(list)
    for name, labels, value in snapshot():
        groups[name].append((labels, value))
    for name in sorted(groups):
        if name not in {"centralbrain_up"}:
            lines.append(f"# TYPE {name} gauge")
        for labels, value in groups[name]:
            if labels:
                rendered = ",".join(f'{k}="{v}"' for k, v in labels.items())
                lines.append(f"{name}{{{rendered}}} {value}")
            else:
                lines.append(f"{name} {value}")
    return "\n".join(lines) + "\n"
