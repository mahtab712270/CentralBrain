"""Structured JSON logs with secret and prompt redaction."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

_REDACT_KEYS = re.compile(
    r"(?i)(token|password|secret|authorization|api[_-]?key|cookie|bearer|dsn|database_url|redis_url)"
)
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]+")
_URL_PW = re.compile(r"(?i)(://[^:/?#\s]+:)([^@/?#\s]+)(@)")


def redact_text(value: str) -> str:
    text = _BEARER.sub(r"\1***", value)
    text = _URL_PW.sub(r"\1***\3", text)
    return text


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _REDACT_KEYS.search(str(k)):
                out[k] = "***"
            else:
                out[k] = redact_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    return value


class RedactingJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
        }
        for key in (
            "request_id",
            "user_id",
            "project",
            "route",
            "tool",
            "duration_ms",
            "status",
            "method",
        ):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(redact_value(payload), default=str, ensure_ascii=False)


def configure_json_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingJsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
