"""Phase B item 3: approval expiry and the owner's pause are visible in live health."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from swift_autotrader import live_service
from swift_autotrader.database.migrate import apply_migrations
from swift_autotrader.live_dispatch import LiveDispatchResult
from swift_autotrader.live_service import entry_control_state, write_live_health

NOW = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)


def _result():
    return LiveDispatchResult("LIVE_CYCLE_COMPLETED", 0, 0, 0, 0, Decimal("0"), 0,
                              last_successful_broker_read_at_utc=NOW.isoformat())


def test_health_reports_approval_expiry_and_pause(tmp_path):
    write_live_health(tmp_path, "RUNNING", result=_result(), now=NOW,
                      approval_expires_at=NOW + timedelta(hours=30),
                      entry_control={"paused": True, "emergency_stop": False,
                                     "reason": "OPERATOR_PAUSE_SWIFT_LIVE_REPAIR"})
    doc = json.loads((tmp_path / "state" / "live-health.json").read_text(encoding="utf-8"))
    assert doc["approval_expires_at_utc"] == (NOW + timedelta(hours=30)).isoformat()
    assert doc["approval_hours_left"] == 30
    assert doc["entries_paused"] is True
    assert doc["pause_reason"] == "OPERATOR_PAUSE_SWIFT_LIVE_REPAIR"
    assert doc["emergency_stop"] is False


def test_entry_control_state_reads_the_pause_read_only(tmp_path):
    db = tmp_path / "live.sqlite3"
    apply_migrations(db)
    with sqlite3.connect(db) as con:
        con.execute("UPDATE paper_engine_control SET paused=1, reason='OPERATOR_PAUSE_X' "
                    "WHERE singleton=1")
    assert entry_control_state(db) == {"paused": True, "emergency_stop": False,
                                       "reason": "OPERATOR_PAUSE_X"}
    assert entry_control_state(tmp_path / "missing.sqlite3") is None  # never creates a DB
    assert not (tmp_path / "missing.sqlite3").exists()


def test_expiry_warning_starts_well_before_expiry():
    assert timedelta(hours=72) <= live_service.EXPIRY_WARNING_WINDOW
