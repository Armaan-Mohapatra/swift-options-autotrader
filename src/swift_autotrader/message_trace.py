"""Metadata-only reconstruction from the existing managed control database.

A message without durable stage evidence stays pending. Never join an unrelated
entry order to a follow-up, guess at a global risk error, or read raw_events.body.
"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from swift_autotrader.windows_runtime import install_mode, validate_install_root


def _code(value: object, fallback: str | None = None) -> str | None:
    if value is None:
        return fallback
    if isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", value):
        return value
    return "REASON_NOT_SAFE_TO_DISPLAY"


def _timestamp(value: str) -> str | None:
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.isoformat() if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def _stage(db: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, str | None]:
    intent, status = row["intent"], row["parser_status"]
    reason = _code(row["parser_reason"])
    if status is None:
        if not row["eligible_for_future_processing"]:
            return "skipped", _code(row["ignored_reason"], "SOURCE_INELIGIBLE")
        return "received", "NO_PARSER_DECISION"
    if status != "RECORDED":
        return "skipped", reason or "PARSER_NOT_RECORDED"
    sid = row["signal_id"]
    if not sid or intent not in {"ENTRY", "CLOSE_100_PERCENT"}:
        return "parsed", reason

    if intent == "ENTRY":
        source = db.execute(
            "SELECT first_revision_id FROM signal_metadata WHERE signal_id=?", (sid,)
        ).fetchone()
        side = "BUY_TO_OPEN"
    else:
        source = db.execute(
            "SELECT first_revision_id FROM signal_close_requests WHERE signal_id=?", (sid,)
        ).fetchone()
        side = "SELL_TO_CLOSE"
    if source is None or source[0] != row["revision_id"]:
        return "parsed", "EXACT_ORDER_LINEAGE_UNAVAILABLE"

    decision = db.execute(
        "SELECT outcome, reason FROM paper_engine_decisions WHERE signal_id=?", (sid,)
    ).fetchone()
    orders = db.execute(
        "SELECT logical_order_id, state, broker_order_id IS NOT NULL AS has_broker_id, "
        "accepted_at_utc IS NOT NULL AS accepted, filled_quantity, requested_quantity "
        "FROM order_intents WHERE signal_id=? AND side=? ORDER BY logical_order_id DESC LIMIT 2",
        (sid, side),
    ).fetchall()
    if len(orders) > 1:
        return "order-intent", "AMBIGUOUS_ORDER_LINEAGE"
    order = orders[0] if orders else None
    signal = db.execute("SELECT state FROM option_signals WHERE signal_id=?", (sid,)).fetchone()
    if order is None:
        if intent == "CLOSE_100_PERCENT":
            if signal and signal[0] == "CLOSED" and decision and decision[0] == "CLOSED_NO_FILL":
                return "closed", "CLOSED_NO_FILL"
            alert = db.execute(
                "SELECT code FROM paper_engine_alerts WHERE signal_id=? AND resolved=0 "
                "AND code IN ('EXIT_PRICE_UNKNOWN','UNFILLED_EXIT','CANCEL_UNCERTAIN',"
                "'EXIT_BLOCKED_MARKET_DATA','UNKNOWN_BROKER_ORDER') ORDER BY alert_id DESC LIMIT 1",
                (sid,),
            ).fetchone()
            return "parsed", _code(alert[0], "CLOSE_ORDER_NOT_RECORDED") if alert else "CLOSE_ORDER_NOT_RECORDED"
        if decision is not None:
            return "risk-checked", _code(decision[1], _code(decision[0]))
        return "parsed", "NO_RISK_DECISION"

    logical_id = order["logical_order_id"]
    state = order["state"]
    confirmed = db.execute(
        "SELECT COALESCE(SUM(filled_quantity),0) FROM order_fills WHERE logical_order_id=?",
        (logical_id,),
    ).fetchone()[0]
    alert = db.execute(
        "SELECT code FROM paper_engine_alerts WHERE logical_order_id=? AND resolved=0 "
        "ORDER BY alert_id DESC LIMIT 1", (logical_id,)
    ).fetchone()
    event = db.execute(
        "SELECT detail FROM order_state_events WHERE logical_order_id=? "
        "ORDER BY event_id DESC LIMIT 1", (logical_id,)
    ).fetchone()
    stop = _code(alert[0]) if alert else None
    if stop is None and state in {"REJECTED", "UNKNOWN", "CANCELED", "CANCEL_PENDING"}:
        stop = _code(event[0]) if event else _code(state)
    if confirmed != order["filled_quantity"]:
        return "order-intent", "FILL_LEDGER_MISMATCH"
    if confirmed > 0:
        if (intent == "CLOSE_100_PERCENT" and signal and signal[0] == "CLOSED"
                and state == "FILLED" and confirmed == order["requested_quantity"]):
            return "closed", stop
        return "filled", stop or ("PARTIALLY_FILLED" if confirmed < order["requested_quantity"] else None)
    if order["has_broker_id"] or order["accepted"]:
        return "submitted", stop or _code(state)
    return "order-intent", stop or _code(state, "NO_BROKER_CONFIRMATION")


def message_trace(root: Path, *, last: int = 20) -> list[dict[str, object]]:
    if not 1 <= last <= 1000:
        raise ValueError("Message trace limit must be 1 through 1000")
    root = validate_install_root(root)
    db_path = root / "data" / ("live.sqlite3" if install_mode(root) == "LIVE" else "swift.sqlite3")
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError("Managed control database is unavailable")
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT r.message_id, r.revision_id, r.received_at_utc, "
            "r.eligible_for_future_processing, r.ignored_reason, "
            "p.intent, p.status AS parser_status, p.reason AS parser_reason, p.signal_id "
            "FROM telegram_messages m JOIN telegram_message_revisions r "
            "ON r.revision_id=m.latest_revision_id "
            "LEFT JOIN signal_parser_decisions p ON p.revision_id=r.revision_id "
            "ORDER BY r.received_at_utc DESC, r.revision_id DESC LIMIT ?", (last,)
        ).fetchall()
        report = []
        for row in rows:
            stage, reason = _stage(db, row)
            report.append({
                "message_id": int(row["message_id"]),
                "received_at_utc": _timestamp(row["received_at_utc"]),
                "parser_decision": (
                    {"intent": _code(row["intent"]), "status": _code(row["parser_status"]),
                     "reason": _code(row["parser_reason"])}
                    if row["parser_status"] is not None else None
                ),
                "last_stage": stage,
                "stop_reason": reason,
            })
        return report
