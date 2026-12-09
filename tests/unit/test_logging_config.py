"""D3: logs must be diagnosable (stable event codes, error classes) without leaking content."""
from __future__ import annotations

import json
import logging

from swift_autotrader.logging_config import SafeJsonFormatter


def _render(msg, args=(), extra=None):
    record = logging.LogRecord("swift_autotrader.live_dispatch", logging.WARNING, __file__, 1,
                               msg, args, None)
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return json.loads(SafeJsonFormatter().format(record))


def test_snake_case_event_codes_are_emitted():
    assert _render("broker_probe_failed")["event"] == "broker_probe_failed"
    assert _render("live_cycle_started")["event"] == "live_cycle_started"


def test_free_text_and_format_strings_stay_redacted():
    assert _render("synthetic secret message text")["event"] == "redacted_event"
    leaked = _render("%s", ("SPY",))
    assert leaked["event"] == "redacted_event" and "SPY" not in json.dumps(leaked)


def test_safe_fields_carry_error_class_and_reason_only():
    doc = _render("broker_probe_failed",
                  extra={"safe": {"error_class": "ConnectionResetError", "attempt": 3}})
    assert doc["error_class"] == "ConnectionResetError" and doc["attempt"] == 3


def test_unknown_or_unsafe_safe_fields_are_dropped():
    doc = _render("broker_probe_failed", extra={"safe": {
        "account": "123456789",                       # not an allowlisted key
        "reason": "token=abc/def?x=1",                 # characters outside the safe set
        "error_class": "A" * 200,                      # too long
    }})
    rendered = json.dumps(doc)
    assert "123456789" not in rendered and "token" not in rendered
    assert "error_class" not in doc and "reason" not in doc


def test_exception_text_is_never_rendered():
    try:
        raise ValueError("secret broker detail 987654")
    except ValueError:
        import sys
        record = logging.LogRecord("swift_autotrader.x", logging.ERROR, __file__, 1,
                                   "broker_read_failed", (), sys.exc_info())
    rendered = SafeJsonFormatter().format(record)
    assert "987654" not in rendered and "secret" not in rendered
    assert json.loads(rendered)["error_class"] == "ValueError"


def test_log_retention_is_bounded_but_useful():
    from swift_autotrader import logging_config
    total = logging_config.LOG_MAX_BYTES * (logging_config.LOG_BACKUP_COUNT + 1)
    assert 50 * 1024 * 1024 <= total <= 200 * 1024 * 1024
