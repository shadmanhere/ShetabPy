"""Structured logging and sensitive data redaction."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TextIO, cast

from shetabpy.config import ShetabConfig

SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "authorization",
        "cookie",
        "set-cookie",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
    }
)

_REDACTED_VALUE = "[REDACTED]"
_STANDARD_RECORD_ATTRS: frozenset[str] = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {"message", "asctime"}
_MANAGED_HANDLER_ATTR = "_shetab_managed"


def _is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower()
    return normalized in SENSITIVE_KEYS or any(
        token in normalized for token in ("password", "secret", "token", "api_key", "apikey")
    )


def redact_value(value: object) -> object:
    """Recursively redact sensitive keys inside mappings and sequences."""
    if isinstance(value, Mapping):
        return redact_mapping(cast("Mapping[object, object]", value))
    if isinstance(value, list):
        return [redact_value(item) for item in cast("list[object]", value)]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in cast("tuple[object, ...]", value))
    return value


def redact_mapping[K](data: Mapping[K, object]) -> dict[str, object]:
    """Return a copy of *data* with sensitive values replaced by '[REDACTED]'."""
    sanitized: dict[str, object] = {}
    for raw_key, raw_val in data.items():
        key = str(raw_key)
        if _is_sensitive_key(key):
            sanitized[key] = _REDACTED_VALUE
        else:
            sanitized[key] = redact_value(raw_val)
    return sanitized


def _extract_extra_fields(record: logging.LogRecord) -> dict[str, object]:
    extras: dict[object, object] = {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_RECORD_ATTRS and not key.startswith("_")
    }
    return redact_mapping(extras)


class JsonLogFormatter(logging.Formatter):
    """Format log records as single-line JSON with sensitive field redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        extras = _extract_extra_fields(record)
        if extras:
            payload["extra"] = extras
        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextLogFormatter(logging.Formatter):
    """Format log records as human-readable text with sensitive field redaction."""

    def format(self, record: logging.LogRecord) -> str:
        timestamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
        base = f"{timestamp} | {record.levelname:<8} | {record.name} | {record.getMessage()}"
        extras = _extract_extra_fields(record)
        if extras:
            rendered = " ".join(f"{key}={value!r}" for key, value in extras.items())
            base = f"{base} | {rendered}"
        if record.exc_info is not None:
            base = f"{base}\n{self.formatException(record.exc_info)}"
        return base


def configure_logging(
    config: ShetabConfig,
    *,
    logger_name: str = "shetabpy",
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure a logger from *config* without adding duplicate managed handlers."""
    logger = logging.getLogger(logger_name)
    logger.setLevel(config.log_level)
    logger.propagate = False

    for existing in list(logger.handlers):
        if getattr(existing, _MANAGED_HANDLER_ATTR, False):
            logger.removeHandler(existing)
            existing.close()

    handler: logging.StreamHandler[TextIO] = logging.StreamHandler(
        stream if stream is not None else sys.stdout
    )
    handler.setLevel(config.log_level)
    setattr(handler, _MANAGED_HANDLER_ATTR, True)
    formatter: logging.Formatter = (
        JsonLogFormatter() if config.log_format == "json" else TextLogFormatter()
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger
