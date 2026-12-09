"""Batch 1 regressions: synthetic files, mock DPAPI, no external services."""
from __future__ import annotations

import asyncio
import json
import multiprocessing
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from swift_autotrader import app
from swift_autotrader.broker import mcp_local_auth as auth
from swift_autotrader.broker.mcp_transport import OAuthEnrollment, authenticated_mcp_client
from swift_autotrader.broker.session_lock import (
    SESSION_BUSY_MESSAGE,
    FileLockTimeout,
    SessionOwnerBusy,
    broker_session_owner,
    exclusive_file_lock,
)
from swift_autotrader.database.migrate import apply_migrations
from swift_autotrader.live_activation import run_status_checks
from swift_autotrader.live_dispatch import LiveDispatchResult
from swift_autotrader.live_health import read_live_health
from swift_autotrader.live_service import write_live_health
from swift_autotrader.message_trace import message_trace
from swift_autotrader.windows_runtime import service_status

NOW = datetime(2026, 11, 21, 15, 30, tzinfo=UTC)


def _fake_storage(path):
    # Exercise the real locking/RMW/replace implementation with synthetic ciphertext.
    sys.modules["win32crypt"] = SimpleNamespace(
        CryptProtectData=lambda data, *_: data,
        CryptUnprotectData=lambda data, *_: (None, data),
    )
    storage = object.__new__(auth.WindowsDPAPITokenStorage)
    storage.path = Path(path)
    return storage


def _write_fields(path, name, start):
    storage = _fake_storage(path)
    start.wait(10)
    for value in range(20):
        storage._set(name, SimpleNamespace(model_dump=lambda mode, value=value: {"value": value}))


def test_two_process_token_rmw_preserves_both_fields(tmp_path):
    path = tmp_path / "oauth.dpapi"
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    processes = [ctx.Process(target=_write_fields, args=(path, name, start))
                 for name in ("tokens", "client_info")]
    try:
        for proc in processes:
            proc.start()
        start.set()
        for proc in processes:
            proc.join(20)
            assert proc.exitcode == 0
        assert json.loads(path.read_bytes()) == {
            "tokens": {"value": 19}, "client_info": {"value": 19},
        }
    finally:
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
            if proc.pid is not None:
                proc.join(5)


def test_lock_times_out_and_releases(tmp_path):
    path = tmp_path / "oauth.dpapi.lock"
    with exclusive_file_lock(path, timeout=0):
        with pytest.raises(FileLockTimeout, match="Timed out acquiring OAuth lock"):
            with exclusive_file_lock(path, timeout=0.05):
                pytest.fail("lock was not exclusive")
    with exclusive_file_lock(path, timeout=0):
        assert path.exists()


def test_replace_retries_transient_sharing_violation(tmp_path, monkeypatch):
    source, destination = tmp_path / "temp", tmp_path / "oauth.dpapi"
    source.write_bytes(b"synthetic")
    replace = auth.os.replace
    attempts = []

    def flaky(src, dst):
        attempts.append(dst)
        if len(attempts) <= 3:
            raise PermissionError("synthetic sharing violation")
        replace(src, dst)

    monkeypatch.setattr(auth.os, "replace", flaky)
    monkeypatch.setattr(auth.time, "sleep", lambda _: None)
    auth._replace_with_retry(str(source), destination)
    assert len(attempts) == 4
    assert destination.read_bytes() == b"synthetic"


def test_replace_permanent_failure_is_bounded(tmp_path, monkeypatch):
    attempts = []

    def denied(*args):
        attempts.append(args)
        raise PermissionError("synthetic sharing violation")

    monkeypatch.setattr(auth.os, "replace", denied)
    monkeypatch.setattr(auth.time, "sleep", lambda _: None)
    with pytest.raises(auth.TokenReplaceError, match="oauth.dpapi after five retries"):
        auth._replace_with_retry(str(tmp_path / "tmp"), tmp_path / "oauth.dpapi")
    assert len(attempts) == 6


def test_second_session_refused_before_sdk_or_network(tmp_path, monkeypatch):
    # Use a real managed storage object but never read credentials or import the SDK.
    storage = object.__new__(auth.WindowsDPAPITokenStorage)
    storage.path = tmp_path / "oauth.dpapi"

    async def forbidden(*_):
        pytest.fail("OAuth callback reached")

    enrollment = OAuthEnrollment(storage, forbidden, forbidden)

    async def open_second():
        async with authenticated_mcp_client(enrollment):
            pytest.fail("second session opened")

    monkeypatch.setattr("swift_autotrader.broker.mcp_transport.build_oauth_provider",
                        lambda *_args, **_kwargs: pytest.fail("OAuth provider constructed"))
    with broker_session_owner(storage.path):
        with pytest.raises(SessionOwnerBusy, match=SESSION_BUSY_MESSAGE):
            asyncio.run(open_second())
    with broker_session_owner(storage.path):
        pass


def _hold_session(path, ready, release):
    with broker_session_owner(path):
        ready.set()
        release.wait(15)


def test_session_owner_is_cross_process(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    path = tmp_path / "oauth.dpapi"
    process = ctx.Process(target=_hold_session, args=(path, ready, release))
    process.start()
    try:
        assert ready.wait(10)
        with pytest.raises(SessionOwnerBusy, match=SESSION_BUSY_MESSAGE):
            with broker_session_owner(path):
                pytest.fail("second process acquired session")
    finally:
        release.set()
        process.join(15)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0
    with broker_session_owner(path):
        pass


@pytest.fixture
def root(tmp_path):
    for part in ("data", "logs", "backups", "secrets", "state", "releases", "config"):
        (tmp_path / part).mkdir()
    (tmp_path / "deployment.json").write_text(json.dumps({
        "product": "swift-options-autotrader", "mode": "LIVE",
        "live_enabled": True, "broker_writes_enabled": True,
    }), encoding="utf-8")
    return tmp_path


def test_live_status_reports_all_gates_despite_missing_candidate(root, capsys):
    before = sorted(str(path.relative_to(root)) for path in root.rglob("*"))
    report = run_status_checks(root, now=NOW)
    gates = {gate["gate"]: gate for gate in report["gates"]}
    assert gates["manifest"]["result"] == "PASS"
    assert gates["candidate"]["result"] == "FAIL"
    assert gates["owner_receipt"]["result"] == "FAIL"
    assert gates["control_db_migrations"]["result"] == "FAIL"
    assert gates["kill_switch_readable"]["result"] == "FAIL"
    assert gates["credentials_present"]["result"] == "FAIL"
    assert len(gates) == 19
    assert report["broker_account_check"]["checked"] is False
    assert app.main(["live-status", "--root", str(root)]) == 2
    assert json.loads(capsys.readouterr().out)["mode"] == "LIVE"
    assert before == sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def test_live_status_invalid_layout_reports_every_gate(tmp_path):
    report = run_status_checks(tmp_path / "missing", now=NOW)
    assert len(report["gates"]) == 19
    assert all(not gate["passed"] for gate in report["gates"])
    assert not (tmp_path / "missing").exists()


def test_live_status_never_opens_session_under_owner_lock(root, monkeypatch):
    async def forbidden(*_args, **_kwargs):
        pytest.fail("broker session attempted")

    monkeypatch.setattr("swift_autotrader.live_activation.readonly_account_check", forbidden)
    with broker_session_owner(root / "secrets" / "oauth.dpapi"):
        report = run_status_checks(root, now=NOW)
        assert report["broker_account_check"]["checked"] is False


def _insert_message(db, mid, *, intent=None, status=None, reason=None, sid=None, eligible=1):
    stamp = (NOW + timedelta(seconds=mid)).isoformat()
    event = db.execute(
        "INSERT INTO raw_events(channel_id,telegram_message_id,received_at_utc,sent_at_utc,body) "
        "VALUES('synthetic',?,?,?,'PRIVATE_MESSAGE_NOT_FOR_OUTPUT')", (str(mid), stamp, stamp)
    ).lastrowid
    revision = db.execute(
        "INSERT INTO telegram_message_revisions(raw_event_id,channel_id,message_id,revision,"
        "event_kind,origin,telegram_sent_at_utc,received_at_utc,content_sha256,"
        "eligible_for_future_processing) VALUES(?,'synthetic',?,0,'new','live',?,?,?,?)",
        (event, mid, stamp, stamp, f"synthetic-{mid}", eligible),
    ).lastrowid
    db.execute(
        "INSERT INTO telegram_messages VALUES('synthetic',?,?,?,?)",
        (mid, revision, stamp, stamp),
    )
    if status is not None:
        db.execute(
            "INSERT INTO signal_parser_decisions VALUES(?,'synthetic',?,?,?,?,?,?)",
            (revision, mid, intent, status, reason, sid, stamp),
        )
    return revision


def _signal(db, sid, state):
    db.execute(
        "INSERT INTO option_signals(signal_id,underlying,option_right,strike,expiration_date,"
        "original_limit,state,created_at_utc) VALUES(?,'SPY','CALL','500','2026-12-18','1',?,?)",
        (sid, state, NOW.isoformat()),
    )


def test_message_trace_existing_tables_and_privacy(root, capsys):
    path = root / "data" / "live.sqlite3"
    apply_migrations(path)
    with closing(sqlite3.connect(path)) as db, db:
        _insert_message(db, 1)
        _insert_message(db, 2, intent="IGNORE_NON_OPTION", status="IGNORED", reason="COMMENTARY")
        _insert_message(db, 3, intent="METADATA_ONLY", status="RECORDED", reason="NO_ADD_METADATA_ONLY")
        for mid, state in ((4, "SEEN"), (5, "SEEN"), (6, "SEEN"), (7, "CLOSED")):
            sid = f"signal-{mid}"
            _signal(db, sid, state)
            rev = _insert_message(db, mid, intent="ENTRY", status="RECORDED", sid=sid)
            db.execute("INSERT INTO signal_metadata VALUES(?,'synthetic',?,'SWING',?)", (sid, mid, rev))
            if mid == 4:
                db.execute("INSERT INTO paper_engine_decisions VALUES(?,'BLOCKED','STALE_ENTRY_NO_REPLAY',?)",
                           (sid, NOW.isoformat()))
            else:
                order_state = {5: "INTENT_RECORDED", 6: "ACCEPTED", 7: "FILLED"}[mid]
                db.execute(
                    "INSERT INTO order_intents(logical_order_id,signal_id,idempotency_key,side,"
                    "requested_quantity,filled_quantity,limit_price,state,broker_order_id) "
                    "VALUES(?,?,?,'BUY_TO_OPEN',1,?,'1',?,?)",
                    (f"{sid}:entry", sid, sid, int(mid == 7), order_state,
                     f"synthetic-{mid}" if mid != 5 else None),
                )
                if mid == 7:
                    db.execute("INSERT INTO order_fills VALUES('buy-fill',?,1,'1',?)",
                               (f"{sid}:entry", NOW.isoformat()))
        close_rev = _insert_message(db, 8, intent="CLOSE_100_PERCENT", status="RECORDED", sid="signal-7")
        db.execute("INSERT INTO signal_close_requests VALUES('signal-7',?,?)",
                   (close_rev, NOW.isoformat()))
        db.execute(
            "INSERT INTO order_intents(logical_order_id,signal_id,idempotency_key,side,"
            "requested_quantity,filled_quantity,limit_price,state,broker_order_id) "
            "VALUES('close','signal-7','close','SELL_TO_CLOSE',1,1,'1','FILLED','synthetic-close')"
        )
        db.execute("INSERT INTO order_fills VALUES('close-fill','close',1,'1',?)", (NOW.isoformat(),))
    rows = message_trace(root)
    assert [row["last_stage"] for row in reversed(rows)] == [
        "received", "skipped", "parsed", "risk-checked", "order-intent", "submitted",
        "filled", "closed",
    ]
    assert rows[4]["stop_reason"] == "STALE_ENTRY_NO_REPLAY"
    assert app.main(["message-trace", "--root", str(root), "--last", "2"]) == 0
    output = capsys.readouterr().out
    assert "PRIVATE_MESSAGE_NOT_FOR_OUTPUT" not in output
    assert "signal-7" not in output and "synthetic-close" not in output
    assert len(json.loads(output)["messages"]) == 2


def test_health_uses_cycle_age_not_process_or_heartbeat_age(root):
    # Fresh broker evidence: these tests are about cycle age, not broker-read age (D2).
    result = LiveDispatchResult("LIVE_CYCLE_COMPLETED", 0, 0, 0, 0, Decimal("0"), 0,
                                last_successful_broker_read_at_utc=NOW.isoformat())
    write_live_health(root, "RUNNING", simulated=True, result=result, now=NOW)
    assert read_live_health(root, now=NOW + timedelta(seconds=120))["status"] == "RUNNING"
    assert read_live_health(root, now=NOW + timedelta(seconds=121))["status"] == "UNHEALTHY"
    assert read_live_health(root, now=NOW - timedelta(seconds=1))["status"] == "UNHEALTHY"
    write_live_health(root, "STARTING", simulated=True, now=NOW + timedelta(seconds=122))
    assert read_live_health(root, now=NOW + timedelta(seconds=123))["status"] == "UNHEALTHY"


def test_runtime_status_uses_cycle_evidence_on_live_install(root):
    # Fresh broker evidence: these tests are about cycle age, not broker-read age (D2).
    result = LiveDispatchResult("LIVE_CYCLE_COMPLETED", 0, 0, 0, 0, Decimal("0"), 0,
                                last_successful_broker_read_at_utc=NOW.isoformat())
    write_live_health(root, "RUNNING", simulated=True, result=result, now=NOW)
    assert service_status(root, now=NOW)["status"] == "RUNNING"
    assert service_status(root, now=NOW + timedelta(seconds=121))["status"] == "UNHEALTHY"
