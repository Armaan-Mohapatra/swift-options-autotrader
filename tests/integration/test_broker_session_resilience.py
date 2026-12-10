"""D1/D2 fault injection: a dead broker session must be detected, block entries and rebuild.

Reproduces the 2026-11-20 field failure: the MCP session died, every read failed every cycle,
yet health said RUNNING/HEALTHY and the client was never rebuilt.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal

import pytest

from swift_autotrader.live_dispatch import BrokerSessionLost
from swift_autotrader.live_service import write_live_health
from tests.integration.test_live_dispatch import dispatch_rig, ingest_alert  # noqa: F401
from tests.unit.test_live_service import test_env  # noqa: F401

ENTRY = "SPY 680C 12/18 @ 1.20"


def _hang_accounts(mcp) -> None:
    original = mcp.call_tool

    async def call_tool(name, arguments):
        if name == "get_accounts":
            await asyncio.sleep(3600)
        return await original(name, arguments)

    mcp.call_tool = call_tool


@pytest.mark.parametrize("fault", [
    PermissionError("401 unauthorized"),            # (c) auth error / expired token
    ConnectionResetError("connection dropped"),     # (b) dropped connection
    RuntimeError("Session terminated"),             # (a) server expired the MCP session
])
def test_dead_session_blocks_new_entries_and_reports_stale(dispatch_rig, fault):
    _, clock, mcp, _, store, dispatcher = dispatch_rig
    mcp.fail_tool("get_accounts", fault)
    ingest_alert(store, clock, ENTRY, 1001)

    result = asyncio.run(dispatcher.run_once())

    assert result.status == "BROKER_READ_STALE"
    assert result.entry_orders_submitted == 0
    assert not mcp.orders  # fail closed: no write was attempted
    assert result.last_successful_broker_read_at_utc is None


def test_hung_probe_times_out_instead_of_blocking_the_loop(dispatch_rig):
    _, clock, mcp, _, store, dispatcher = dispatch_rig
    dispatcher.broker_probe_timeout_seconds = 0.05
    _hang_accounts(mcp)
    ingest_alert(store, clock, ENTRY, 1001)

    result = asyncio.run(asyncio.wait_for(dispatcher.run_once(), timeout=10))

    assert result.status == "BROKER_READ_STALE"
    assert not mcp.orders


def test_reads_go_stale_only_after_the_threshold(dispatch_rig):
    _, clock, mcp, _, _, dispatcher = dispatch_rig
    first = asyncio.run(dispatcher.run_once())
    assert first.status == "LIVE_CYCLE_COMPLETED"
    good_read = first.last_successful_broker_read_at_utc
    assert good_read is not None

    mcp.fail_tool("get_accounts", ConnectionResetError())
    clock.advance(dispatcher.broker_read_stale_seconds)  # exactly at the threshold: still fresh
    assert asyncio.run(dispatcher.run_once()).status == "LIVE_CYCLE_COMPLETED"
    clock.advance(1)
    stale = asyncio.run(dispatcher.run_once())
    assert stale.status == "BROKER_READ_STALE"
    assert stale.last_successful_broker_read_at_utc == good_read


def test_consecutive_probe_failures_request_a_session_rebuild(dispatch_rig):
    _, _, mcp, _, _, dispatcher = dispatch_rig
    mcp.fail_tool("get_accounts", ConnectionResetError())
    for _ in range(dispatcher.probe_failures_before_reconnect - 1):
        asyncio.run(dispatcher.run_once())
    with pytest.raises(BrokerSessionLost):
        asyncio.run(dispatcher.run_once())


def test_recovered_session_restores_entries(dispatch_rig):
    _, clock, mcp, _, store, dispatcher = dispatch_rig
    mcp.fail_tool("get_accounts", ConnectionResetError())
    assert asyncio.run(dispatcher.run_once()).status == "BROKER_READ_STALE"

    mcp.clear_faults()
    clock.advance(1)
    ingest_alert(store, clock, ENTRY, 1001)
    result = asyncio.run(dispatcher.run_once())

    assert result.status == "LIVE_CYCLE_COMPLETED"
    assert result.entry_orders_submitted == 1


def test_probe_is_rate_limited_while_healthy(dispatch_rig):
    _, clock, mcp, _, _, dispatcher = dispatch_rig
    asyncio.run(dispatcher.run_once())
    clock.advance(5)
    asyncio.run(dispatcher.run_once())
    probes = [name for name, _ in mcp.calls if name == "get_accounts"]
    assert len(probes) == 1  # the second cycle reused the fresh read: no 5 s broker polling


def test_health_file_can_never_say_running_while_reads_are_stale(dispatch_rig, tmp_path):
    _, _, mcp, _, _, dispatcher = dispatch_rig
    mcp.fail_tool("get_accounts", ConnectionResetError())
    result = asyncio.run(dispatcher.run_once())

    write_live_health(tmp_path, "RUNNING", result=result)
    doc = json.loads((tmp_path / "state" / "live-health.json").read_text(encoding="utf-8"))

    assert doc["status"] == "DEGRADED"
    assert doc["last_dispatch_status"] == "BROKER_READ_STALE"
    assert doc["last_successful_broker_read_at_utc"] is None


def test_stale_notification_is_raised_and_resolved(dispatch_rig):
    db_path, clock, mcp, _, _, dispatcher = dispatch_rig
    mcp.fail_tool("get_accounts", ConnectionResetError())
    asyncio.run(dispatcher.run_once())

    def open_codes():
        with sqlite3.connect(db_path) as db:
            return {r[0] for r in db.execute(
                "SELECT source_code FROM local_notifications WHERE acknowledged=0")}

    assert "BROKER_READ_STALE" in open_codes()
    mcp.clear_faults()
    clock.advance(1)
    asyncio.run(dispatcher.run_once())
    assert "BROKER_READ_STALE" not in open_codes()


# --- service level: the MCP client is rebuilt in-process (D1) --------------------------------

def test_live_service_rebuilds_a_dead_session_and_keeps_running(test_env, monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime

    from swift_autotrader import live_service
    from tests.fixtures.live_mocks import FakeClock, StatefulFakeMCP

    root, settings, _ = test_env
    clock = FakeClock(datetime(2026, 11, 16, 15, 30, 0, tzinfo=UTC))
    sessions: list[StatefulFakeMCP] = []
    stop = asyncio.Event()

    @asynccontextmanager
    async def factory_ctx():
        fake = StatefulFakeMCP(account_number="live-acc-123", buying_power=Decimal("10000.00"),
                               clock=clock)
        sessions.append(fake)
        if len(sessions) == 1:
            # The first session dies right after startup verification (field failure, D1).
            original = fake.call_tool
            seen = {"accounts": 0}

            async def dying(name, arguments):
                if name == "get_accounts":
                    seen["accounts"] += 1
                    if seen["accounts"] > 2:  # 1 = accounts(), 2 = verify_account()
                        raise ConnectionResetError("session gone")
                return await original(name, arguments)
            fake.call_tool = dying
        else:
            stop.set()  # the rebuilt session ends the test after its startup
        yield fake

    monkeypatch.setattr(live_service, "RECONNECT_BASE_SECONDS", 0.0)
    asyncio.run(live_service.run_live_service(
        settings, root, client_override=factory_ctx, clock=clock,
        interval_seconds=0.01, stop_event=stop, approval_override=None,
    ))

    assert len(sessions) == 2  # rebuilt exactly once, not resubmitting anything
    assert not sessions[0].orders and not sessions[1].orders
    health = json.loads((root / "state" / "live-health.json").read_text(encoding="utf-8"))
    assert health["status"] == "STOPPED"


def test_non_reconnectable_override_still_fails_loudly(test_env):
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime

    from swift_autotrader import live_service
    from tests.fixtures.live_mocks import FakeClock, StatefulFakeMCP

    root, settings, _ = test_env
    clock = FakeClock(datetime(2026, 11, 16, 15, 30, 0, tzinfo=UTC))
    fake = StatefulFakeMCP(account_number="live-acc-123", buying_power=Decimal("10000.00"),
                           clock=clock)
    calls = {"n": 0}
    original = fake.call_tool

    async def dying(name, arguments):
        if name == "get_accounts":
            calls["n"] += 1
            if calls["n"] > 2:
                raise ConnectionResetError("session gone")
        return await original(name, arguments)
    fake.call_tool = dying

    @asynccontextmanager
    async def single():
        yield fake

    with pytest.raises(BrokerSessionLost):
        asyncio.run(live_service.run_live_service(
            settings, root, client_override=single(), clock=clock, interval_seconds=0.01))
    health = json.loads((root / "state" / "live-health.json").read_text(encoding="utf-8"))
    assert health["status"] == "FAILED"


def test_supervisor_health_reader_degrades_on_stale_broker_evidence(tmp_path):
    from datetime import UTC, datetime, timedelta

    from swift_autotrader.live_health import MAX_BROKER_READ_AGE_SECONDS, read_live_health

    now = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)
    state = tmp_path / "state"
    state.mkdir()

    def write(read_at):
        (state / "live-health.json").write_text(json.dumps({
            "status": "RUNNING", "last_completed_cycle_at_utc": now.isoformat(),
            "last_successful_broker_read_at_utc": read_at,
        }), encoding="utf-8")

    write((now - timedelta(seconds=10)).isoformat())
    assert read_live_health(tmp_path, now=now)["status"] == "RUNNING"
    write((now - timedelta(seconds=MAX_BROKER_READ_AGE_SECONDS + 1)).isoformat())
    stale = read_live_health(tmp_path, now=now)
    assert stale["status"] == "DEGRADED" and stale["reason"] == "BROKER_READ_STALE"
    write(None)  # a RUNNING record with no broker evidence at all is not healthy
    assert read_live_health(tmp_path, now=now)["status"] == "DEGRADED"


def test_exit_missed_during_downtime_raises_critical_alarm(dispatch_rig):
    """A recovered (downtime) exit never trades, but with an open position it must alarm."""
    from datetime import timedelta

    from swift_autotrader.telegram.events import EventKind, EventOrigin, TelegramMessage
    from tests.integration.test_live_dispatch import CHANNEL_ID

    db_path, clock, mcp, _, store, dispatcher = dispatch_rig
    ingest_alert(store, clock, ENTRY, 1001)
    asyncio.run(dispatcher.run_once())
    mcp.fill_order(next(iter(mcp.orders)), filled_quantity=1, fill_price=Decimal("1.20"))
    clock.advance(5)
    asyncio.run(dispatcher.run_once())

    store.ingest(TelegramMessage(
        CHANNEL_ID, 1002, clock.now() - timedelta(minutes=30), clock.now(), "SPY ALL OUT",
        kind=EventKind.NEW, origin=EventOrigin.RECOVERED, reply_to_message_id=1001,
    ), session_started_at_utc=clock.now() - timedelta(minutes=5))
    clock.advance(5)
    result = asyncio.run(dispatcher.run_once())

    assert result.close_orders_submitted == 0  # recovered history never trades
    with sqlite3.connect(db_path) as db:
        codes = {r[0] for r in db.execute(
            "SELECT source_code FROM local_notifications WHERE acknowledged=0")}
    assert "EXIT_MISSED_DURING_DOWNTIME" in codes
