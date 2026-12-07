"""Structured metadata-only logs: never include message bodies or secrets."""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler


_EVENT = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_CLASS = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_COMPONENT = re.compile(r"^swift_autotrader(?:[.][a-z][a-z0-9_]{0,63})*$")


class SafeJsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Callers must use static event names; never interpolate arguments.
        event = record.msg
        doc = {
            "timestamp_utc": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "component": record.name if _COMPONENT.fullmatch(record.name) else "external",
            "event": event if isinstance(event, str) and not record.args
            and _EVENT.fullmatch(event) else "redacted_event",
        }
        error = record.exc_info[1] if record.exc_info else None
        name = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else getattr(record, "error_class", None)
        if isinstance(name, str) and _CLASS.fullmatch(name):
            doc["error_class"] = name
        code = getattr(record, "error_code", None)
        if code is None and error is not None:
            code = getattr(error, "error_code", getattr(error, "code", None))
        if isinstance(code, str) and _CODE.fullmatch(code):
            doc["error_code"] = code
        status = getattr(record, "http_status", None)
        if status is None and error is not None:
            status = getattr(error, "status_code", getattr(getattr(error, "response", None), "status_code", None))
        if type(status) is int and 100 <= status <= 599:
            doc["http_status"] = status
        return json.dumps(doc, sort_keys=True)


def configure_logging(level: str = "INFO") -> None:
    log_path = os.environ.get("SWIFT_WORKER_LOG")
    if log_path:
        handler = RotatingFileHandler(
            log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
    else:
        handler = logging.StreamHandler()
    handler.setFormatter(SafeJsonFormatter())
    root = logging.getLogger("swift_autotrader")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False
