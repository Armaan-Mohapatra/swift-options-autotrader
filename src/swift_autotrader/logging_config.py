"""Structured metadata-only logs: never include message bodies or secrets."""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler

LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 10
_EVENT = re.compile(r"[a-z][a-z0-9_]{2,63}")
# Metadata a caller may attach with extra={"safe": {...}}: fixed codes and class names only.
_SAFE_KEYS = frozenset({
    "error_class", "reason", "step", "attempt", "delay_seconds", "worker", "exit_code", "status",
})
_SAFE_TEXT = re.compile(r"[A-Za-z0-9_ .:-]{1,80}")


def _safe_fields(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, object] = {}
    for key, value in raw.items():
        if key not in _SAFE_KEYS:
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        if isinstance(value, str) and not _SAFE_TEXT.fullmatch(value):
            continue
        out[key] = value
    return out


class SafeJsonFormatter(logging.Formatter):
    """Metadata-only JSON. The event is the caller's snake_case code; anything else
    (free text, format strings, record args) is redacted. Exception text is never
    rendered: only its class name."""

    def format(self, record: logging.LogRecord) -> str:
        msg = record.msg if isinstance(record.msg, str) else ""
        doc: dict[str, object] = {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "component": record.name.split(".")[0],
            "logger": record.name,
            "event": msg if _EVENT.fullmatch(msg) else "redacted_event",
        }
        if doc["event"] != "redacted_event":
            doc.update(_safe_fields(getattr(record, "safe", None)))
            if record.exc_info and record.exc_info[0] is not None:
                doc["error_class"] = record.exc_info[0].__name__
        return json.dumps(doc, sort_keys=True)


def configure_logging(level: str = "INFO") -> None:
    log_path = os.environ.get("SWIFT_WORKER_LOG")
    if log_path:
        handler = RotatingFileHandler(
            # D6: bounded at 110 MiB per worker; 2 MiB x 3 kept only ~36 h of evidence.
            log_path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
    else:
        handler = logging.StreamHandler()
    handler.setFormatter(SafeJsonFormatter())
    root = logging.getLogger("swift_autotrader")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False
