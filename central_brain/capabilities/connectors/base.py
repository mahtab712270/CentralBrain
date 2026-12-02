"""Adapter contract, backoff helper and connector secrets."""

from __future__ import annotations

import os
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from central_brain.models import ValidationError

_SECRET_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


@dataclass
class FetchedItem:
    external_id: str
    version: str
    title: str
    url: str = ""
    ext: str = ""
    modified_at: str = ""
    data: bytes | None = None
    text: str | None = None
    mime: str = ""
    locator: str = ""  # where to load it from (never stored); defaults to external_id


@dataclass
class Listing:
    items: list[FetchedItem]
    complete: bool  # True when every source item was listed (enables delete-at-source)
    all_ids: set[str]


class Adapter(Protocol):
    kind: str

    def list_changed(self, known: dict[str, str], max_items: int) -> Listing: ...

    def load(self, item: FetchedItem) -> FetchedItem: ...


class RetryAfter(Exception):
    """Raised by API adapters on HTTP 429 / 503 with an optional Retry-After."""

    def __init__(self, seconds: float | None = None) -> None:
        super().__init__(f"retry after {seconds}")
        self.seconds = seconds


def with_backoff(
    fn: Callable[[], Any], *, retries: int = 5, base: float = 1.0, cap: float = 300.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Call ``fn``; on RetryAfter wait (Retry-After or exponential + jitter) and retry."""
    attempt = 0
    while True:
        try:
            return fn()
        except RetryAfter as exc:
            attempt += 1
            if attempt > retries:
                raise
            wait = exc.seconds if exc.seconds is not None else base * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
            sleep(min(cap, max(0.0, float(wait))))


def secrets_dir() -> Path:
    return Path(os.environ.get("CENTRALBRAIN_SECRETS_DIR") or "/data/secrets")


def validate_secret_ref(ref: str) -> str:
    ref = (ref or "").strip()
    if ref and not _SECRET_REF.match(ref):
        raise ValidationError("secret_ref must be a plain file name inside data/secrets/")
    return ref


def read_secret(ref: str) -> str:
    """Read a connector secret file. Never log or display the value."""
    ref = validate_secret_ref(ref)
    if not ref:
        raise ValidationError("This connector needs a secret file in data/secrets/")
    root = secrets_dir().resolve()
    path = (root / ref).resolve()
    if root not in path.parents:
        raise ValidationError("secret_ref must stay inside data/secrets/")
    if not path.is_file():
        raise ValidationError(f"Secret file '{ref}' not found in data/secrets/")
    return path.read_text(encoding="utf-8").strip()


def iter_nonempty(values: Iterable[str]) -> list[str]:
    return [v.strip() for v in values if v and v.strip()]
