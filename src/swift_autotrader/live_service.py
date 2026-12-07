"""Standalone production LIVE options trading service for Swift AutoTrader.

Connects to Robinhood Agentic MCP under explicit owner authorization.
Ingests authentic signals from the designated Telegram channel, validates
options eligibility, exact-limit pricing, buying power, and risk limits, and
submits live buy/sell orders with durable reconciliation.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic_ns

from swift_autotrader.broker.base import BrokerOrderState
from swift_autotrader.broker.mcp_local_auth import (
    LocalAuthNotConfigured,
    WindowsDPAPITokenStorage,
    load_pinned_agentic_account,
)
from swift_autotrader.broker.mcp_paper_data import (
    ExchangeCalendarsSession,
    MCPReadOnlyOptionData,
    SessionCalendar,
)
from swift_autotrader.broker.mcp_transport import OAuthEnrollment, owned_mcp_session_factory
from swift_autotrader.broker.robinhood_mcp import (
    MCPContractError,
    MCPReadError,
    RobinhoodMCPBroker,
)
from swift_autotrader.broker.session_recovery import (
    BrokerReauthRequired,
    BrokerReconciliationRequired,
    BrokerReconnectRequired,
    ObservedMCPClient,
    exception_metadata,
    retry_delay,
)
from swift_autotrader.config import ConfigurationError, Settings, validate_private_path
from swift_autotrader.live_dispatch import LiveDispatcher, LiveDispatchResult, parse_while_offline
from swift_autotrader.notifications.alerts import NotificationCenter
from swift_autotrader.orders.acceptance_scope import AcceptanceScope, load_acceptance_scope
from swift_autotrader.orders.commands import OrderSide
from swift_autotrader.orders.engine import ReconciliationError
from swift_autotrader.orders.exposure_state import has_active_exposure
from swift_autotrader.orders.unattended_approval import (
    RECEIPT_NAME,
    UnattendedApproval,
    UnattendedApprovalError,
    UnattendedApprovalInactive,
    load_unattended_approval,
)

log = logging.getLogger("swift_autotrader.live_service")

# Owner-visible warning window before an unattended approval runs out.
EXPIRY_WARNING_WINDOW = timedelta(hours=24)


def validate_live_install_root(root: Path) -> Path:
    """Validate managed installation root for live execution."""
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise RuntimeError("Swift install directory not present")
    marker = root / "deployment.json"
    if not marker.is_file() or marker.is_symlink():
        raise RuntimeError("Managed installation marker is missing")
    document = json.loads(marker.read_text(encoding="utf-8"))
    if document.get("product") != "swift-options-autotrader":
        raise RuntimeError("Unsafe or unknown installation manifest")
    for part in ("data", "logs", "backups", "secrets", "state", "releases"):
        location = root / part
        if location.is_symlink() or not location.is_dir():
            raise RuntimeError("Missing or redirected managed directory")
    return root


async def _forbid_interactive_authorization(*_args, **_kwargs):
    raise BrokerReauthRequired("Unattended live service cannot initiate browser authorization")


def token_file(root: Path) -> Path:
    """Return managed OAuth token storage path with directory validation."""
    managed = validate_live_install_root(root)
    destination = (managed / "secrets" / "oauth.dpapi").resolve()
    if destination.parent != (managed / "secrets").resolve():
        raise LocalAuthNotConfigured("Untrusted MCP token location")
    return destination


def write_stop_marker_durable(root: Path, reason: str = "STOP", filename: str = "stop.request") -> Path:
    """Durably persist stop marker using atomic write, flush, fsync and atomic replace.

    Fails closed by raising RuntimeError on any OSError instead of swallowing.
    """
    root = Path(root).resolve()
    state_dir = root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / filename
    tmp = state_dir / f"{filename}.{os.getpid()}.{monotonic_ns()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(reason)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except OSError as exc:
        log.critical("Failed to durably write stop marker %s: %s", target, exc)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Failed to durably persist stop marker {filename}: {exc}") from exc
    return target


def _has_active_orders_or_positions(db_path: Path) -> bool:
    """Check if there are any non-terminal orders or open positions in the database."""
    return has_active_exposure(db_path)


def write_live_health(
    root: Path,
    state: str,
    *,
    result: LiveDispatchResult | None = None,
    open_positions: int = 0,
    daily_loss: Decimal = Decimal("0"),
    simulated: bool = False,
    entries_allowed: bool = True,
    now: datetime | None = None,
    last_completed_cycle_at_utc: datetime | None = None,
    last_successful_broker_read_at_utc: datetime | None = None,
    worker_started_at_utc: datetime | None = None,
    reason: str | None = None,
) -> None:
    """Record cycle evidence, not a certificate of trading authorization."""
    timestamp = now if now is not None else datetime.now(UTC)
    if state == "RUNNING":
        if result is not None:
            last_completed_cycle_at_utc = timestamp
        if result is None:
            state = "STARTING"
        elif result.status != "LIVE_CYCLE_COMPLETED" or result.unresolved_exit_count:
            state = "DEGRADED"
    health_file = root / "state" / "live-health.json"
    health_file.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "status": state,
        "as_of_utc": timestamp.isoformat(),
        "last_completed_cycle_at_utc": (
            last_completed_cycle_at_utc.isoformat() if last_completed_cycle_at_utc else None
        ),
        "last_successful_broker_read_at_utc": (
            last_successful_broker_read_at_utc.isoformat() if last_successful_broker_read_at_utc else None
        ),
        "worker_started_at_utc": (worker_started_at_utc or timestamp).isoformat(),
        "reason": reason,
        "pid": os.getpid(),
        "mode": "LIVE",
        "live_enabled": True,
        "broker_writes_configured": True,
        "broker_writes_enabled": not simulated and state in {"RUNNING", "DEGRADED"},
        "simulation": simulated,
        "health_scope": "CYCLE_AND_BROKER_READ_EVIDENCE",
        "live_certified": False,
        "last_dispatch_status": result.status if result is not None else None,
        "open_positions_count": result.open_positions_count if result else open_positions,
        "realized_daily_loss_usd": str(result.realized_daily_loss_usd if result else daily_loss),
        "last_cancellations": result.cancellations if result else 0,
        "last_entry_submissions": result.entry_orders_submitted if result else 0,
        "last_close_submissions": result.close_orders_submitted if result else 0,
        "unresolved_exit_count": result.unresolved_exit_count if result else None,
        "exit_entry_hold": bool(result.unresolved_exit_count) if result else None,
        # Receipt only. The owner's pause is separate: check EntriesStatus, not this field.
        "approval_allows_entries": entries_allowed,
    }
    tmp = health_file.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(health_file)
    finally:
        tmp.unlink(missing_ok=True)


def _approval_notices(center, approval: UnattendedApproval, now: datetime, notified: set[str]) -> None:
    """Make the receipt's expiry visible through the existing local notifications, once per code."""
    if approval.active(now):
        if approval.expires_at - now > EXPIRY_WARNING_WINDOW or "EXPIRING" in notified:
            return
        code, severity = "UNATTENDED_APPROVAL_EXPIRING", "WARNING"
    else:
        if "EXPIRED" in notified:
            return
        code, severity = "UNATTENDED_APPROVAL_EXPIRED", "ERROR"
    try:
        center.record("APPLICATION", code, source_key="unattended-approval",
                      severity=severity, at=now)
    except (OSError, sqlite3.Error, ValueError):
        log.warning("approval_notice_failed", exc_info=True)
        return
    notified.add("EXPIRED" if code.endswith("EXPIRED") else "EXPIRING")


async def run_live_service(
    config: Settings,
    root: Path,
    *,
    once: bool = False,
    single_entry: bool = False,
    authorized_symbol: str | None = None,
    target_message_id: int | None = None,
    interval_seconds: float = 5.0,
    stop_event: asyncio.Event | None = None,
    client_override=None,
    clock=None,
    calendar: SessionCalendar | None = None,
    acceptance_scope: AcceptanceScope | None = None,
    approval_override: UnattendedApproval | None = None,
) -> None:
    """Run production live execution dispatcher loop with complete safety validation.

    ``approval_override`` is a test seam only: production always loads the owner receipt.
    """
    config.validate()

    # Fail closed on non-live configuration
    if not config.is_live or not config.allow_broker_writes:
        raise ConfigurationError(
            "Live service requires LIVE_ENABLED=true and ALLOW_BROKER_WRITES=true"
        )
    if config.broker_backend != "robinhood_mcp":
        raise ConfigurationError("Live service requires BROKER_BACKEND='robinhood_mcp'")
    if config.telegram_channel_id is None:
        raise ConfigurationError("Live service requires a designated authorized Telegram channel ID")

    managed_root = validate_live_install_root(root)

    # Check persistent stop markers
    for marker in ("stop.request", "SWIFT_REVIEWED_STOP"):
        if (managed_root / "state" / marker).exists():
            write_live_health(managed_root, "STOPPED", simulated=client_override is not None)
            raise RuntimeError(f"Persistent stop marker active: {marker}")

    # Production is distinct from the paper installation. Never allow local
    # flags alone to turn a paper journal or credential store into a live one.
    # Mock-client tests exercise the service without reaching local credentials.
    approved_account = config.robinhood_mcp_account
    unattended_approval: UnattendedApproval | None = None
    if client_override is None:
        document = json.loads((managed_root / "deployment.json").read_text(encoding="utf-8"))
        if (document.get("mode") != "LIVE" or document.get("live_enabled") is not True
                or document.get("broker_writes_enabled") is not True):
            write_live_health(managed_root, "FAILED")
            raise LocalAuthNotConfigured("Managed installation is not approved for production execution")
        live_db = managed_root / "data" / "live.sqlite3"
        if (config.db_path.resolve() != live_db or config.db_path.is_symlink()
                or not live_db.is_file() or getattr(live_db.lstat(), "st_file_attributes", 0) & 0x400):
            write_live_health(managed_root, "FAILED")
            raise LocalAuthNotConfigured("A distinct managed production journal is required")
        pinned_account = load_pinned_agentic_account(managed_root)
        if approved_account != pinned_account:
            write_live_health(managed_root, "FAILED")
            raise LocalAuthNotConfigured("Configured account differs from local account binding")
        if single_entry:
            # Exact local operator receipt required; symbol-only CLI flags
            # do not authorize any real transaction. Never load from checkout.
            if once:
                raise LocalAuthNotConfigured("Single-entry lifecycle service cannot run with --once")
            receipt = validate_private_path(
                managed_root / "secrets" / "supervised-authorization.json",
                install_root=managed_root, managed_name="supervised-authorization.json",
                allowed_modes=("LIVE",),
            )
            acceptance_scope = load_acceptance_scope(receipt, account=pinned_account)
        else:
            # Unrestricted multi-entry execution needs a separate, expiring owner
            # receipt that caps every configured ceiling. Flags alone never suffice.
            try:
                approval_path = validate_private_path(
                    managed_root / "secrets" / RECEIPT_NAME,
                    install_root=managed_root, managed_name=RECEIPT_NAME,
                    allowed_modes=("LIVE",),
                )
                unattended_approval = load_unattended_approval(
                    approval_path, account=pinned_account, settings=config,
                    now=(clock or (lambda: datetime.now(UTC)))(),
                )
            except UnattendedApprovalInactive:
                # Missing or expired receipt is an entry denial, not permission to
                # skip parser work or abandon already-owned positions.
                unattended_approval = None
            except (ConfigurationError, UnattendedApprovalError) as exc:
                write_live_health(managed_root, "FAILED")
                raise LocalAuthNotConfigured(
                    f"Unattended live execution is not approved: {exc}"
                ) from exc
    if client_override is not None:
        unattended_approval = approval_override
    if acceptance_scope is not None and not single_entry:
        raise ConfigurationError("Acceptance scope requires single-entry mode")

    # A single owner lock spans every successive authenticated session. Fake
    # contexts are injected only by tests; real credentials remain in DPAPI.
    reusable_override = client_override is not None and not hasattr(client_override, "__aenter__")
    if client_override is not None:
        def factory():
            return client_override() if reusable_override else client_override

        owner_ctx = contextlib.nullcontext(factory)
    else:
        path = token_file(managed_root)
        if not path.is_file():
            raise LocalAuthNotConfigured("Robinhood OAuth tokens not found in managed secrets directory")
        enrollment = OAuthEnrollment(
            WindowsDPAPITokenStorage(path, install_root=managed_root),
            _forbid_interactive_authorization, _forbid_interactive_authorization,
            redirect_uri="http://127.0.0.1:8766/callback",
        )
        owner_ctx = owned_mcp_session_factory(enrollment)

    current_time = clock or (lambda: datetime.now(UTC))
    simulated = client_override is not None
    center = NotificationCenter(config.db_path)
    notified: set[str] = set()

    def entry_approved() -> bool:
        if single_entry:
            return True  # Exact supervised scope is still checked at its existing write boundary.
        if unattended_approval is None:
            return simulated and approval_override is None
        return unattended_approval.active(current_time())

    def stopping() -> bool:
        return bool((stop_event is not None and stop_event.is_set()) or any(
            os.path.lexists(managed_root / "state" / marker)
            for marker in ("stop.request", "SWIFT_REVIEWED_STOP")
        ))

    def local_parse() -> None:
        parse_while_offline(config.db_path, config.telegram_channel_id, current_time(),
                            entries_allowed=entry_approved(), max_age_seconds=config.telegram_max_live_age_seconds)

    async def wait(seconds: float) -> None:
        # Wake for shutdown and local parsing during a long backoff. No call
        # to the broker is permitted until the entire delay has elapsed.
        remaining = seconds
        while remaining > 0 and not stopping():
            local_parse()
            step = min(remaining, 5.0)
            if stop_event is None:
                await asyncio.sleep(step)
            else:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=step)
                except TimeoutError:
                    pass
            remaining -= step

    with owner_ctx as open_session:
        started = current_time()
        last_result = None
        last_completed = None
        last_broker_read = None
        attempts = 0
        blocked_logged = False
        terminal_reauth = False

        def health(state: str, reason: str | None = None) -> None:
            write_live_health(
                managed_root, state, result=last_result, simulated=simulated,
                entries_allowed=entry_approved(), now=current_time(),
                worker_started_at_utc=started, last_completed_cycle_at_utc=last_completed,
                last_successful_broker_read_at_utc=last_broker_read, reason=reason,
            )

        health("STARTING")
        try:
            while not stopping():
                monitor = None
                if not entry_approved():
                    local_parse()
                try:
                    async with open_session() as raw_client:
                        monitor = ObservedMCPClient(raw_client)
                        mcp_broker = RobinhoodMCPBroker(
                            monitor, approved_account_number=approved_account,
                        )
                        matched_account = await _pinned_account(mcp_broker, approved_account)
                        last_broker_read = current_time()
                        provider = MCPReadOnlyOptionData(
                            mcp_broker, calendar=calendar or ExchangeCalendarsSession(),
                            contracts_per_signal=config.max_contracts_per_signal, clock=clock,
                        )
                        dispatcher = LiveDispatcher(
                            config.db_path, config.telegram_channel_id, mcp_broker,
                            matched_account, provider, config, clock=clock,
                            single_entry=single_entry, authorized_symbol=authorized_symbol,
                            target_message_id=target_message_id, acceptance_scope=acceptance_scope,
                        )
                        # Preserve both the broker's independent account pin check
                        # and the engine's ordinary reconcile-before-write cycle.
                        await asyncio.to_thread(dispatcher.live_broker.verify_account)
                        await asyncio.to_thread(_reconcile_session_journal, dispatcher.live_broker)
                        monitor.require_connected()
                        monitor.writes_ready = True
                        if not single_entry:
                            dispatcher.live_broker.submission_guard = (
                                lambda intent: intent.side is not OrderSide.BUY_TO_OPEN or entry_approved()
                            )
                        if attempts:
                            log.info("session_reconnected")
                        center.resolve("APPLICATION", "BROKER_SESSION_UNAVAILABLE", source_key="live-session")
                        center.resolve("APPLICATION", "BROKER_REAUTH_REQUIRED", source_key="live-session")
                        last_probe = current_time()
                        probe_ok = True
                        while not stopping():
                            now_utc = current_time()
                            allowed = entry_approved()
                            if unattended_approval is not None:
                                _approval_notices(center, unattended_approval, now_utc, notified)
                            if not allowed and not blocked_logged:
                                log.warning("approval_expired", extra={"error_code": "UNATTENDED_APPROVAL_EXPIRED"})
                                center.record("APPLICATION", "UNATTENDED_APPROVAL_EXPIRED",
                                              source_key="unattended-approval", at=now_utc)
                                blocked_logged = True
                            # The extra liveness probe is rate limited; existing
                            # order preflight/account checks remain unchanged.
                            if (now_utc - last_probe).total_seconds() >= 60:
                                last_probe = now_utc
                                failures_before = monitor.failed_reads
                                try:
                                    await _pinned_account(mcp_broker, approved_account)
                                    last_broker_read = current_time()
                                    probe_ok = True
                                    monitor.writes_ready = True
                                except PermissionError:
                                    raise
                                except (MCPReadError, MCPContractError, ConnectionError, TimeoutError) as exc:
                                    if monitor.failed_reads == failures_before:
                                        monitor.failure(exc)
                                    monitor.require_connected()
                                    probe_ok = False
                                    monitor.writes_ready = False
                            if not probe_ok:
                                local_parse()
                                health("DEGRADED", "BROKER_READ_FAILED")
                                if once:
                                    return
                                await wait(interval_seconds)
                                continue
                            last_result = await dispatcher.run_once(entries_allowed=allowed)
                            last_completed = current_time()
                            monitor.cycle(last_result.broker_failure_code)
                            monitor.require_connected()
                            health("RUNNING")
                            if last_result.status == "LIVE_CYCLE_COMPLETED":
                                attempts = 0
                            if single_entry:
                                with contextlib.closing(sqlite3.connect(str(config.db_path))) as con:
                                    buys_count = con.execute(
                                        "SELECT count(*) FROM order_intents WHERE side='BUY_TO_OPEN'"
                                    ).fetchone()[0]
                                if buys_count > 0 and (not _has_active_orders_or_positions(config.db_path) or once):
                                    write_stop_marker_durable(managed_root, "STOP")
                                    health("STOPPED")
                                    return
                            if once:
                                health("STOPPED")
                                return
                            # In the healthy path do not run the offline parser,
                            # because entry/follow-up order must stay causal.
                            try:
                                await asyncio.wait_for(
                                    stop_event.wait() if stop_event else asyncio.sleep(interval_seconds),
                                    timeout=interval_seconds,
                                )
                            except TimeoutError:
                                pass
                except Exception as exc:
                    code, status = exception_metadata(exc)
                    if monitor is not None and monitor.reauth_required:
                        code = "BROKER_REAUTH_REQUIRED"
                    if code == "BROKER_REAUTH_REQUIRED":
                        terminal_reauth = True
                        log.warning("reauth_required", exc_info=True, extra={"error_code": code, "http_status": status})
                        center.record("APPLICATION", code, source_key="live-session", severity="CRITICAL")
                        health("UNHEALTHY", code)
                        # A human must stop/re-enroll/restart. Keep the lock and
                        # local classification alive, but never retry OAuth.
                        while not stopping() and not once:
                            await wait(5.0)
                        return
                    if isinstance(exc, PermissionError):
                        raise  # Pin or policy mismatch: no retry or alternative account.
                    if not (isinstance(exc, (MCPReadError, MCPContractError, BrokerReconnectRequired,
                                            BrokerReconciliationRequired, ReconciliationError))
                            or code in {"BROKER_AUTH_FAILED", "BROKER_TRANSPORT_FAILED", "BROKER_RATE_LIMITED"}
                            or (monitor is not None and monitor.needs_reconnect)):
                        raise
                    log.warning("session_reconnect_started", exc_info=True,
                                extra={"error_code": code, "http_status": status})
                    center.record("APPLICATION", "BROKER_SESSION_UNAVAILABLE",
                                  source_key="live-session", severity="CRITICAL")
                    state = "STARTING" if last_completed is None and (current_time() - started).total_seconds() <= 180 else "UNHEALTHY"
                    health(state, "BROKER_RECONCILIATION_REQUIRED"
                           if isinstance(exc, (BrokerReconciliationRequired, ReconciliationError)) else "BROKER_RECONNECTING")
                    if once:
                        return
                    if simulated and not reusable_override:
                        raise BrokerReconnectRequired("Synthetic session factory required for recovery") from exc
                    await wait(retry_delay(attempts))
                    attempts += 1
        except BaseException:
            health("FAILED")
            raise
        finally:
            if stopping() and not terminal_reauth:
                health("STOPPED")


async def _pinned_account(broker: RobinhoodMCPBroker, account_number: str):
    accounts = await broker.accounts()
    matches = [account for account in accounts if account.account_number == account_number]
    if len(matches) != 1 or not matches[0].eligible:
        raise PermissionError("Configured account is absent, ambiguous or ineligible")
    return matches[0]


def _reconcile_session_journal(broker) -> None:
    """Refresh each possibly sent journal order before enabling writes on a session.

    Reuse the existing authoritative reconciliation operation; never resubmit,
    infer an unknown fill, or modify the journal schema.
    """
    with broker._db() as db:
        rows = db.execute(
            "SELECT logical_id FROM live_orders WHERE write_attempted=1 OR broker_id IS NOT NULL"
        ).fetchall()
    for row in rows:
        status = broker.get_order(str(row[0]))
        if status.state is BrokerOrderState.UNKNOWN:
            raise BrokerReconciliationRequired("Existing order outcome remains unknown")
