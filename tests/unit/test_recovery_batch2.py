"""Offline recovery checks; all transport and account responses are synthetic."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from swift_autotrader.broker.mcp_transport import (
    OAuthEnrollment,
    authenticated_mcp_client,
    owned_mcp_session_factory,
)
from swift_autotrader.broker.session_lock import SessionOwnerBusy, broker_session_owner
from swift_autotrader.broker.session_recovery import (
    BrokerReauthRequired,
    BrokerReconciliationRequired,
    BrokerReconnectRequired,
    ObservedMCPClient,
    exception_metadata,
    retry_delay,
)
from swift_autotrader.live_dispatch import LiveDispatcher, LiveDispatchResult
from swift_autotrader.live_health import read_live_health
from swift_autotrader.live_service import run_live_service, write_live_health
from swift_autotrader.logging_config import SafeJsonFormatter
from swift_autotrader.notifications.alerts import NotificationCenter
from tests.fixtures.live_mocks import FakeClock, StatefulFakeMCP
from tests.unit.test_live_service import test_env as test_env

NOW = datetime(2026, 11, 21, 15, 30, tzinfo=UTC)


def result():
    return LiveDispatchResult("LIVE_CYCLE_COMPLETED", 0, 0, 0, 0, Decimal("0"), 0)


def test_broker_liveness_and_startup_grace(test_env):
    root, _, _ = test_env
    write_live_health(root, "STARTING", simulated=True, now=NOW, worker_started_at_utc=NOW)
    assert read_live_health(root, now=NOW + timedelta(seconds=180))["status"] == "STARTING"
    assert read_live_health(root, now=NOW + timedelta(seconds=181))["status"] == "UNHEALTHY"
    at = NOW + timedelta(seconds=301)
    write_live_health(root, "RUNNING", simulated=True, result=result(), now=at,
                      worker_started_at_utc=NOW, last_successful_broker_read_at_utc=NOW)
    report = read_live_health(root, now=at)
    assert report["status"] == "UNHEALTHY"
    assert report["reason"] == "BROKER_READ_STALE"
    assert report["broker_read_age_seconds"] == 301
    both = read_live_health(root, now=at + timedelta(seconds=121))
    assert both["reason"] == "BROKER_READ_STALE"
    assert both["broker_health"] == both["cycle_health"] == "STALE"
    write_live_health(root, "RUNNING", simulated=True, result=result(), now=at,
                      worker_started_at_utc=NOW, last_successful_broker_read_at_utc=at)
    assert read_live_health(root, now=at)["status"] == "RUNNING"
    assert read_live_health(root, now=at + timedelta(seconds=121))["reason"] == "DISPATCHER_CYCLE_STALE"


def test_logging_metadata_without_secret_or_exception_text():
    formatter = SafeJsonFormatter()

    class SyntheticHTTPError(Exception):
        code = "BROKER_AUTH_FAILED"
        status_code = 401

    try:
        raise SyntheticHTTPError("private payload and token=not-for-logs")
    except SyntheticHTTPError as exc:
        record = logging.LogRecord("swift_autotrader.live_service", logging.WARNING,
                                   __file__, 1, "broker_read_failed", (),
                                   (type(exc), exc, exc.__traceback__))
    rendered = formatter.format(record)
    data = json.loads(rendered)
    assert data["event"] == "broker_read_failed"
    assert data["component"] == "swift_autotrader.live_service"
    assert data["error_class"] == "SyntheticHTTPError"
    assert data["http_status"] == 401 and data["error_code"] == "BROKER_AUTH_FAILED"
    assert "private payload" not in rendered and "not-for-logs" not in rendered
    record.msg = "token=synthetic-private-token"
    assert json.loads(formatter.format(record))["event"] == "redacted_event"
    record.msg = "broker_read_failed"
    record.args = ("synthetic-private-token",)
    assert json.loads(formatter.format(record))["event"] == "redacted_event"


def test_three_consecutive_read_errors_trigger_recovery_and_no_write_retry():
    class Client:
        calls = 0

        async def call_tool(self, name, arguments):
            self.calls += 1
            return {"isError": True}

    async def scenario():
        client = Client()
        observed = ObservedMCPClient(client)
        observed.writes_ready = True
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await observed.call_tool("get_accounts", {})
        assert observed.needs_reconnect
        with pytest.raises(BrokerReconnectRequired):
            await observed.call_tool("place_option_order", {})
        assert client.calls == 3

    asyncio.run(scenario())
    assert [retry_delay(i) for i in range(8)] == [5, 10, 20, 40, 80, 160, 300, 300]


def test_new_session_cannot_write_before_reconciliation():
    async def scenario():
        class Client:
            async def call_tool(self, *_):
                pytest.fail("write reached transport before reconciliation")

        observed = ObservedMCPClient(Client())
        with pytest.raises(BrokerReconciliationRequired):
            await observed.call_tool("place_option_order", {})

    asyncio.run(scenario())


def test_session_owner_survives_transport_replacement(tmp_path, monkeypatch):
    path = tmp_path / "oauth.dpapi"
    storage = SimpleNamespace(session_owner=lambda: broker_session_owner(path))

    async def forbidden(*_):
        pytest.fail("interactive OAuth reached")

    enrollment = OAuthEnrollment(storage, forbidden, forbidden)
    opened = []

    @asynccontextmanager
    async def fake_transport(_enrollment, **_kwargs):
        opened.append(object())
        yield opened[-1]

    monkeypatch.setattr("swift_autotrader.broker.mcp_transport._open_authenticated_client", fake_transport)

    async def scenario():
        with owned_mcp_session_factory(enrollment) as factory:
            async with factory():
                pass
            with pytest.raises(SessionOwnerBusy):
                async with authenticated_mcp_client(enrollment):
                    pytest.fail("other session acquired owner lock")
            async with factory():
                pass
        assert len(opened) == 2
        with broker_session_owner(path):
            pass

    asyncio.run(scenario())


def test_service_rebuilds_dead_session_in_process(test_env, monkeypatch):
    root, settings, _ = test_env
    clock = FakeClock(NOW)
    clients = [StatefulFakeMCP(account_number=settings.robinhood_mcp_account,
                               buying_power=Decimal("10000"), clock=clock) for _ in range(2)]
    opened = []
    closed = []
    cycles = []
    first_call = clients[0].call_tool
    original = LiveDispatcher.run_once
    reconciliations = []

    def verify_reconciliation(broker):
        # The service must call reconciliation before lifting the proxy write gate.
        assert not broker.client.writes_ready
        reconciliations.append(len(opened))

    monkeypatch.setattr("swift_autotrader.live_service._reconcile_session_journal", verify_reconciliation)

    async def dead(name, args):
        if cycles:
            raise ConnectionError("synthetic disconnected session")
        return await first_call(name, args)

    clients[0].call_tool = dead

    @asynccontextmanager
    async def factory():
        index = len(opened)
        opened.append(index)
        try:
            yield clients[index]
        finally:
            closed.append(index)

    async def scenario():
        stop = asyncio.Event()

        async def cycle(dispatcher, **kwargs):
            cycles.append(len(opened))
            # First session passed startup but loses connectivity on a read.
            await dispatcher.mcp.accounts()
            answer = await original(dispatcher, **kwargs)
            stop.set()
            return answer

        monkeypatch.setattr(LiveDispatcher, "run_once", cycle)
        monkeypatch.setattr("swift_autotrader.live_service.retry_delay", lambda _: 0)
        await asyncio.wait_for(run_live_service(settings, root, client_override=factory,
                                               clock=clock, stop_event=stop,
                                               interval_seconds=0.01), timeout=5)

    asyncio.run(scenario())
    assert opened == closed == [0, 1]
    assert cycles == [1, 2]
    assert reconciliations == [1, 2]
    assert not clients[0].orders and not clients[1].orders
    report = json.loads((root / "state" / "live-health.json").read_text())
    assert report["status"] == "STOPPED"
    assert report["last_successful_broker_read_at_utc"] == NOW.isoformat()


def test_human_reauth_stops_retries_and_records_notification(test_env):
    root, settings, db = test_env
    attempts = []

    @asynccontextmanager
    async def factory():
        attempts.append(1)
        raise BrokerReauthRequired("synthetic interactive authorization required")
        yield  # pragma: no cover

    async def scenario():
        stop = asyncio.Event()
        worker = asyncio.create_task(run_live_service(
            settings, root, client_override=factory, clock=lambda: NOW,
            stop_event=stop, interval_seconds=0.01,
        ))
        try:
            for _ in range(100):
                if "BROKER_REAUTH_REQUIRED" in [n.code for n in NotificationCenter(db).pending()]:
                    break
                await asyncio.sleep(0.01)
            assert len(attempts) == 1
            assert read_live_health(root, now=NOW)["reason"] == "BROKER_REAUTH_REQUIRED"
            assert "BROKER_REAUTH_REQUIRED" in [n.code for n in NotificationCenter(db).pending()]
        finally:
            stop.set()
            await asyncio.wait_for(worker, timeout=5)

    asyncio.run(scenario())
    assert len(attempts) == 1


def test_invalid_grant_is_terminal_structured_error():
    class TokenError(Exception):
        error = "invalid_grant"

    assert exception_metadata(TokenError("not logged"))[0] == "BROKER_REAUTH_REQUIRED"


def test_periodic_probe_rate_limited_when_idle(test_env, monkeypatch):
    root, settings, _ = test_env
    clock = FakeClock(NOW)
    client = StatefulFakeMCP(account_number=settings.robinhood_mcp_account,
                             buying_power=Decimal("10000"), clock=clock)
    original = client.call_tool
    calls = []

    async def observed(name, arguments):
        if name == "get_accounts":
            calls.append(clock.now())
        return await original(name, arguments)

    client.call_tool = observed

    @asynccontextmanager
    async def factory():
        yield client

    async def scenario():
        stop = asyncio.Event()
        count = 0

        async def cycle(_dispatcher, **_kwargs):
            nonlocal count
            count += 1
            if count == 4:
                stop.set()
            clock.advance(30)
            return result()

        monkeypatch.setattr(LiveDispatcher, "run_once", cycle)
        await asyncio.wait_for(run_live_service(settings, root, client_override=factory, clock=clock,
                                               stop_event=stop, interval_seconds=0.001), timeout=5)

    asyncio.run(scenario())
    # Two existing independent startup account checks, then one additional
    # idle liveness probe at 60 seconds; no new probe at 30 or 90 seconds.
    assert calls == [NOW, NOW, NOW + timedelta(seconds=60)]
