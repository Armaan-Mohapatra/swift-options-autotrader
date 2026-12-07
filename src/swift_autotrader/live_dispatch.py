"""Unattended LIVE Trading Dispatcher for SwiftTrades -> Robinhood Agentic MCP.

Coordinates the end-to-end pipeline:
1. Ingests Telegram signals from the local SQLite store.
2. Resolves option contracts, expirations, and live quotes from Robinhood.
3. Keeps the exact original alert premium as the entry limit (no price chasing).
4. Checks all risk and safety gates (buying power, $999 premium). LIVE has NO daily net-loss
   stop (owner decision, Issue #42, NO_DAILY_LOSS_STOP); the $750 breaker is PAPER-only.
5. Submits buy-to-open and sell-to-close orders through Robinhood Agentic MCP.
6. Reconciles broker order states, fills, and cancellations.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from swift_autotrader.broker.live_broker import (
    LiveBroker,
    engine_kill_switch,
    entry_signal_gate,
)
from swift_autotrader.broker.mcp_paper_data import MCPReadOnlyOptionData
from swift_autotrader.broker.robinhood_mcp import (
    MCPAccount,
    MCPContractError,
    MCPReadError,
    RobinhoodMCPBroker,
)
from swift_autotrader.config import Settings
from swift_autotrader.live_runtime import BorrowedMCPLoop
from swift_autotrader.notifications.alerts import NotificationCenter
from swift_autotrader.orders.acceptance_scope import AcceptanceScope
from swift_autotrader.orders.commands import OrderIntent, OrderSide
from swift_autotrader.orders.engine import PaperOrderEngine
from swift_autotrader.orders.exit_policy import ExitQuote
from swift_autotrader.orders.exposure_state import active_signal_ids
from swift_autotrader.orders.risk import RiskCeilings
from swift_autotrader.parser.rules import SignalIntent, parse_message
from swift_autotrader.signals.identity import OptionContract
from swift_autotrader.signals.lineage import SignalMatcher, StaticInstrumentCatalog

log = logging.getLogger("swift_autotrader.live_dispatch")

# Sequential read-only MCP calls (discover, account, buying power, chains, instruments,
# quote, review per contract) measured 0.4-1.5 s each. 15 s overall was too tight
# for a multi-contract cycle, and the timeout surfaced as an empty error message.
SNAPSHOT_TIMEOUT_SECONDS = 30.0
MARKET_FAILURE_CODES = (
    "MARKET_DATA_UNAVAILABLE",
    "MARKET_DATA_TIMEOUT",
    "MARKET_CONTRACT_UNVERIFIED",
    "MARKET_BROKER_READ_FAILED",
)


def _market_failure_code(exc: BaseException) -> str:
    """Fixed, actionable code per failure class; exception text is never stored."""
    if isinstance(exc, asyncio.TimeoutError):
        return "MARKET_DATA_TIMEOUT"
    if isinstance(exc, MCPContractError):
        return "MARKET_CONTRACT_UNVERIFIED"
    if isinstance(exc, MCPReadError):
        return "MARKET_BROKER_READ_FAILED"
    return "MARKET_DATA_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class LiveDispatchResult:
    status: str
    parsed_events: int
    entry_orders_submitted: int
    close_orders_submitted: int
    cancellations: int
    realized_daily_loss_usd: Decimal
    open_positions_count: int
    unresolved_exit_count: int = 0
    broker_failure_code: str | None = None


class LiveDispatcher:
    """Production live trading dispatcher with comprehensive safety gates."""

    def __init__(
        self,
        db_path: Path,
        channel_id: int,
        mcp_broker: RobinhoodMCPBroker,
        account: MCPAccount,
        provider: MCPReadOnlyOptionData,
        settings: Settings,
        *,
        clock: Callable[[], datetime] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        single_entry: bool = False,
        authorized_symbol: str | None = None,
        target_message_id: int | None = None,
        acceptance_scope: AcceptanceScope | None = None,
    ):
        # The premium ceiling is an explicit owner decision. There is deliberately no
        # trade-count or aggregate-exposure cap: buying power alone bounds exposure.
        premium_cap = settings.max_premium_per_signal_usd
        if not premium_cap.is_finite() or premium_cap <= 0:
            raise PermissionError("Live dispatch requires an explicit positive premium ceiling")
        if settings.live_journal_path is None:
            raise PermissionError("Live dispatch requires the separate durable live journal")
        self.db_path = Path(db_path)
        self.channel_id = channel_id
        self.mcp = mcp_broker
        self.account = account
        self.provider = provider
        self.settings = settings
        self.clock = clock or (lambda: datetime.now(UTC))
        self.single_entry = single_entry
        self.authorized_symbol = authorized_symbol.strip().upper() if authorized_symbol else None
        self.target_message_id = target_message_id
        self.acceptance_scope = acceptance_scope
        if acceptance_scope is not None:
            if not single_entry or acceptance_scope.account != account.account_number or acceptance_scope.channel_id != channel_id:
                raise PermissionError("Supervised account/channel scope mismatch")
            if self.authorized_symbol not in (None, acceptance_scope.contract.underlying) or target_message_id not in (None, acceptance_scope.message_id):
                raise PermissionError("Supervised command scope mismatch")
            self.authorized_symbol = acceptance_scope.contract.underlying
            self.target_message_id = acceptance_scope.message_id

        # Risk limits derived from settings
        self.limits = RiskCeilings(
            contracts_per_signal=settings.max_contracts_per_signal,
            premium_per_signal_usd=settings.max_premium_per_signal_usd,
            total_exposure_usd=settings.max_total_exposure_usd,
            entry_max_age_seconds=settings.telegram_max_live_age_seconds,
            daily_net_loss_usd=None,
        )

        # ONE canonical live broker. It shares the service's authenticated MCP client (single
        # OAuth session) and runs its coroutines on that client's own event loop.
        try:
            borrowed = BorrowedMCPLoop(asyncio.get_running_loop())
        except RuntimeError:
            borrowed = BorrowedMCPLoop(loop) if loop is not None else None
        self.live_broker = LiveBroker(
            settings.live_journal_path, self.mcp.client,
            account_number=self.account.account_number, writes_enabled=True,
            kill_switch=engine_kill_switch(self.db_path),
            signal_gate=entry_signal_gate(self.db_path),
            clock=self.clock, loop=borrowed, loss_limit=None,
        )

        # Preflight store
        from swift_autotrader.orders.risk import PaperPreflight
        self.preflight = PaperPreflight()

        # Engine configured in LIVE mode
        self.engine = PaperOrderEngine(
            self.db_path,
            self.live_broker,
            preflight=self.preflight,
            limits=self.limits,
            clock=self.clock,
            live_mode=True,
            entry_authorizer=self._authorize_entry if self.single_entry else None,
        )
        self.notifications = NotificationCenter(self.db_path)
        if self.acceptance_scope is not None:
            self.live_broker.submission_guard = self._authorize_submission

    def _authorize_entry(self, db, signal, intent: OrderIntent, now: datetime) -> bool:
        # Called within the engine's BEGIN IMMEDIATE transaction. Enforce one
        # durable attempted entry even when two dispatch cycles race.
        if db.execute("SELECT 1 FROM order_intents WHERE side='BUY_TO_OPEN' LIMIT 1").fetchone():
            return False
        scope = self.acceptance_scope
        if scope is None:
            # Existing isolated simulation callers only. The real service
            # refuses single-entry startup without an exact local receipt.
            return True
        row = db.execute(
            "SELECT m.channel_id,m.source_message_id,m.first_revision_id,t.latest_revision_id "
            "FROM signal_metadata m JOIN telegram_messages t "
            "ON t.channel_id=m.channel_id AND t.message_id=m.source_message_id "
            "WHERE m.signal_id=?", (str(signal["signal_id"]),),
        ).fetchone()
        if row is None or int(row[2]) != int(row[3]):
            return False
        return scope.permits(
            account=self.account.account_number, channel_id=int(row[0]),
            message_id=int(row[1]), revision_id=int(row[2]),
            contract=intent.contract, quantity=intent.quantity,
            limit=intent.limit_price, now=now,
        )

    def _authorize_submission(self, intent: OrderIntent) -> bool:
        """Re-check exact scope at the broker boundary. Exits are not blocked."""
        if intent.side is not OrderSide.BUY_TO_OPEN:
            return True
        scope = self.acceptance_scope
        if scope is None:
            return True
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(self.db_path))) as db:
            row = db.execute(
                "SELECT m.channel_id,m.source_message_id,m.first_revision_id,t.latest_revision_id,"
                "o.state,o.broker_order_id,(SELECT count(*) FROM order_intents WHERE side='BUY_TO_OPEN') "
                "FROM order_intents o JOIN signal_metadata m ON m.signal_id=o.signal_id "
                "JOIN telegram_messages t ON t.channel_id=m.channel_id AND t.message_id=m.source_message_id "
                "WHERE o.logical_order_id=?", (intent.logical_order_id,),
            ).fetchone()
        if row is None or int(row[2]) != int(row[3]):
            return False  # unknown intent or superseded Telegram revision
        if row[4] != "INTENT_RECORDED" or row[5] is not None or int(row[6]) != 1:
            return False  # duplicate / already-submitted / extra entry
        return scope.permits(
            account=self.account.account_number, channel_id=int(row[0]),
            message_id=int(row[1]), revision_id=int(row[2]),
            contract=intent.contract, quantity=intent.quantity,
            limit=intent.limit_price, now=self.clock(),
        )

    def _verify_supervised_journal(self) -> None:
        scope = self.acceptance_scope
        if scope is None:
            return
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(self.db_path))) as db:
            rows = db.execute(
                "SELECT o.side,o.requested_quantity,o.limit_price,s.underlying,s.option_right,s.strike,"
                "s.expiration_date,m.channel_id,m.source_message_id,m.first_revision_id "
                "FROM order_intents o LEFT JOIN option_signals s ON s.signal_id=o.signal_id "
                "LEFT JOIN signal_metadata m ON m.signal_id=o.signal_id"
            ).fetchall()
        from datetime import date

        from swift_autotrader.signals.identity import OptionRight
        buys = 0
        for row in rows:
            contract = OptionContract(row[3], OptionRight(row[4]), Decimal(row[5]), date.fromisoformat(row[6]))
            if (contract != scope.contract or int(row[7]) != scope.channel_id
                    or int(row[8]) != scope.message_id or int(row[9]) != scope.revision_id):
                raise PermissionError("Existing journal contains out-of-scope orders")
            if row[0] == "BUY_TO_OPEN":
                buys += 1
                if row[1] != scope.quantity or not Decimal("0") < Decimal(row[2]) <= scope.maximum_limit:
                    raise PermissionError("Existing buy differs from supervised receipt")
            elif row[0] != "SELL_TO_CLOSE":
                raise PermissionError("Unknown journal order side")
        if buys > 1 or (rows and buys != 1):
            raise PermissionError("Supervised journal contains ambiguous ownership")

    async def run_once(self, *, entries_allowed: bool = True) -> LiveDispatchResult:
        """Execute one complete live cycle.

        ``entries_allowed=False`` (approval expired) still runs exits, watchdog
        cancellations and P/L housekeeping; it only withholds new entries.
        """
        self._verify_supervised_journal()
        now = self.clock()
        log.info("dispatch_cycle_started")
        # Classify local alerts before any potentially blocking broker read.
        matcher = SignalMatcher(self.db_path, self.channel_id)
        pending_entries, pending_followups, active = self._get_pending_and_active(
            now, entries_allowed=entries_allowed,
        )
        decisions = []
        if not pending_entries and pending_followups:
            decisions = matcher.process_pending(limit=len(pending_followups), revision_ids=pending_followups)
            pending_followups = []
        if not entries_allowed:
            block_recorded_entries(self.db_path, self.channel_id, now)

        # 1. Watchdog: Cancel due unfilled orders off-thread
        watchdog = await asyncio.to_thread(
            self.engine.run_cycle,
            allow_entries=False,
            process_closes=False,
        )

        # Broker-side housekeeping: 60-minute expiry backstop and reconciliation.
        # LIVE daily P&L is not an entry gate under the explicitly changed owner policy.
        await asyncio.to_thread(self._broker_housekeeping)
        # Surface engine refusals, paper-engine alerts and Telegram connection state
        # in the live notification store every cycle (scan() is idempotent).
        self.notifications.scan(at=now)

        # Check durable acceptance state in database
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(self.db_path))) as con:
            row = con.execute("SELECT count(*) FROM order_intents WHERE side='BUY_TO_OPEN'").fetchone()
            existing_buys = int(row[0]) if row else 0

        # 2. Local alerts were classified before broker housekeeping.
        engine_paused = bool(self.engine.health().get("paused", False))
        if pending_entries and (not entries_allowed or engine_paused):
            for revision_id, _message_id, _alert in pending_entries:
                self.notifications.record(
                    "APPLICATION", "TELEGRAM_ENTRY_OBSERVED_PAUSED",
                    source_key=f"revision:{revision_id}", severity="INFO", at=now,
                )
        if not entries_allowed:
            pending_entries = []

        target_revision_ids: list[int] | None = None
        if self.single_entry:
            allow_entries = False
            allowed_signal_ids: frozenset[str] | None = frozenset()
            if existing_buys > 0:
                entries = []
            elif pending_entries:
                target_rev_id, _mid, target_alert = pending_entries[0]
                entries = [target_alert]
                target_revision_ids = [target_rev_id]
            else:
                entries = []
        else:
            allow_entries = entries_allowed
            allowed_signal_ids = None
            entries = [p[2] for p in pending_entries]

        # 3. Fetch live market data snapshot from Robinhood MCP. The clock is read
        # here, after watchdog and housekeeping, so quote freshness is measured
        # against this snapshot rather than the cycle start.
        snapshot = None
        if entries or active:
            try:
                snapshot = await asyncio.wait_for(
                    self.provider.snapshot(entries, active, self.clock()),
                    timeout=SNAPSHOT_TIMEOUT_SECONDS,
                )
                snapshot.validate(self.clock(), max_age_seconds=30)
            except Exception as exc:
                code = _market_failure_code(exc)
                # Exception text is not stored: it can carry broker detail.
                log.warning("broker_read_failed", exc_info=True, extra={"error_code": code})
                if pending_followups:
                    decisions.extend(matcher.process_pending(limit=len(pending_followups), revision_ids=pending_followups))
                self.notifications.record("APPLICATION", code, source_key="live-dispatch")
                if active:  # open positions cannot be priced, so exits are waiting
                    self.notifications.record("APPLICATION", "EXIT_BLOCKED_MARKET_DATA",
                                              source_key="live-dispatch", severity="CRITICAL")
                realized_loss = await asyncio.to_thread(
                    self.engine.cumulative_realized_daily_loss, now
                )
                return LiveDispatchResult(
                    status="MARKET_DATA_UNAVAILABLE",
                    parsed_events=len(decisions),
                    broker_failure_code=code,
                    entry_orders_submitted=0,
                    close_orders_submitted=0,
                    cancellations=watchdog.cancellation_requests,
                    realized_daily_loss_usd=realized_loss,
                    open_positions_count=len(active),
                    unresolved_exit_count=await asyncio.to_thread(self.engine.unresolved_exit_count),
                )

        # 4. Process parser decisions for verified contracts
        exit_quotes: dict[OptionContract, ExitQuote] = {}
        if snapshot:
            for code in (*MARKET_FAILURE_CODES, "EXIT_BLOCKED_MARKET_DATA"):  # recovered
                self.notifications.resolve("APPLICATION", code, source_key="live-dispatch")
            self.preflight.instruments.clear()
            self.preflight.instruments.update(snapshot.instruments)
            catalog = StaticInstrumentCatalog(snapshot.instruments.keys())
            matcher.catalog = catalog
            if self.single_entry:
                revisions_to_process = []
                if target_revision_ids:
                    revisions_to_process.extend(target_revision_ids)
                if pending_followups:
                    revisions_to_process.extend(pending_followups)
                if revisions_to_process:
                    decisions.extend(matcher.process_pending(limit=len(revisions_to_process), revision_ids=revisions_to_process))
            else:
                revisions_to_process = [p[0] for p in pending_entries] + pending_followups
                if revisions_to_process:
                    decisions.extend(matcher.process_pending(limit=len(revisions_to_process), revision_ids=revisions_to_process))

            for contract, quote in snapshot.quotes.items():
                inst_check = snapshot.instruments.get(contract)
                if inst_check and inst_check.market_session_open:
                    exit_quotes[contract] = ExitQuote(
                        contract, quote.bid, inst_check.premium_tick, quote.observed_at_utc
                    )

        if not snapshot and pending_followups:
            decisions.extend(matcher.process_pending(limit=len(pending_followups), revision_ids=pending_followups))

        # 5. Run the live execution cycle off-thread
        if self.single_entry:
            valid_sids = []
            if decisions and existing_buys == 0:
                for d in decisions:
                    if d.intent == "ENTRY" and d.signal_id and d.status == "RECORDED":
                        with closing(sqlite3.connect(str(self.db_path))) as con:
                            sig = con.execute(
                                "SELECT underlying FROM option_signals WHERE signal_id=?",
                                (d.signal_id,),
                            ).fetchone()
                        if sig:
                            if self.authorized_symbol is not None and sig[0].upper() != self.authorized_symbol:
                                log.warning(
                                    "Signal %s underlying %s does not match authorized %s",
                                    d.signal_id, sig[0], self.authorized_symbol,
                                )
                                continue
                            valid_sids.append(d.signal_id)
            if valid_sids and entries_allowed:
                allowed_signal_ids = frozenset([valid_sids[0]])
                allow_entries = True
            else:
                allowed_signal_ids = frozenset()
                allow_entries = False

        cycle = await asyncio.to_thread(
            self.engine.run_cycle,
            quotes=exit_quotes,
            entry_quotes=snapshot.quotes if snapshot else None,
            allow_entries=allow_entries,
            process_closes=True,
            allowed_signal_ids=allowed_signal_ids,
        )

        # Reporting telemetry remains separate from the LIVE entry decision.
        realized_loss = await asyncio.to_thread(
            self.engine.cumulative_realized_daily_loss, now
        )
        # Broker submission and risk-denial outcomes, one notification per event.
        if cycle.entry_submissions:
            self.notifications.record("APPLICATION", "ENTRY_SUBMITTED", severity="INFO",
                                      source_key=f"live-dispatch:entry:{now.isoformat()}")
        if cycle.close_submissions:
            self.notifications.record("APPLICATION", "CLOSE_SUBMITTED", severity="INFO",
                                      source_key=f"live-dispatch:close:{now.isoformat()}")

        return LiveDispatchResult(
            status="LIVE_CYCLE_COMPLETED",
            parsed_events=len(decisions),
            entry_orders_submitted=cycle.entry_submissions,
            close_orders_submitted=cycle.close_submissions,
            cancellations=watchdog.cancellation_requests + cycle.cancellation_requests,
            realized_daily_loss_usd=realized_loss,
            open_positions_count=len(active),
            unresolved_exit_count=await asyncio.to_thread(self.engine.unresolved_exit_count),
        )

    def _broker_housekeeping(self) -> None:
        """Run order-expiry housekeeping without daily P&L reads."""
        for step in (self.live_broker.review_expired_entries,):
            try:
                step()
            except Exception:  # noqa: BLE001 - entries stay denied by the write preflight
                log.warning("broker_housekeeping_failed", exc_info=True,
                            extra={"error_code": "BROKER_HOUSEKEEPING_FAILED"})
        for obsolete in ("DAILY_PNL_UNVERIFIED", "DAILY_PNL_OVERNIGHT_UNVERIFIED"):
            self.notifications.resolve(
                "APPLICATION", obsolete, source_key="live-dispatch",
            )

    def _entry_fresh(self, sent_at: str | None, now: datetime) -> bool:
        """Same 0..limit rule as the receipt and the engine; unparseable time fails closed."""
        try:
            sent = datetime.fromisoformat(str(sent_at).replace("Z", "+00:00"))
        except ValueError:
            return False
        if sent.tzinfo is None:
            return False
        return 0 <= (now - sent).total_seconds() <= self.settings.telegram_max_live_age_seconds

    def _expire_entry(self, revision_id: int, message_id: int, intent: str = "ENTRY") -> None:
        """Close a stale pending alert so it can never become actionable later."""
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(self.db_path), timeout=10)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO signal_parser_decisions(revision_id,channel_id,message_id,"
                "intent,status,reason,signal_id,processed_at_utc) "
                "VALUES(?,?,?,?,'SKIPPED','ALERT_STALE_EXPIRED',NULL,"
                "strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (revision_id, str(self.channel_id), message_id, intent),
            )
        self.notifications.record("APPLICATION", "ALERT_STALE_EXPIRED",
                                  source_key=f"live-dispatch:{revision_id}", severity="WARNING")

    def _get_pending_and_active(
        self, now: datetime, *, entries_allowed: bool = True,
    ) -> tuple[list[tuple[int, int, Any]], list[int], list[OptionContract]]:
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(str(self.db_path))) as db, db:
            pending = db.execute(
                "SELECT r.revision_id, r.message_id, e.body, r.eligible_for_future_processing, r.telegram_sent_at_utc "
                "FROM telegram_message_revisions r "
                "JOIN raw_events e ON e.event_id=r.raw_event_id "
                "LEFT JOIN signal_parser_decisions p ON p.revision_id=r.revision_id "
                "WHERE r.channel_id=? AND p.revision_id IS NULL "
                "ORDER BY r.revision_id ASC LIMIT 500",
                (str(self.channel_id),),
            ).fetchall()

            active_ids = active_signal_ids(db)
            active_rows = [
                row[1:] for row in db.execute(
                    "SELECT signal_id, underlying, option_right, strike, expiration_date "
                    "FROM option_signals"
                ).fetchall() if str(row[0]) in active_ids
            ]

        from datetime import date

        from swift_autotrader.signals.identity import OptionRight
        active = [
            OptionContract(row[0], OptionRight(row[1]), Decimal(row[2]), date.fromisoformat(row[3]))
            for row in active_rows
        ]
        entries = []
        followup_rev_ids = []
        for rid, mid, body, eligible, sent_at in pending:
            alert = parse_message(body)
            if alert.intent is SignalIntent.ENTRY and not entries_allowed:
                record_entry_denial(self.db_path, self.channel_id, rid, mid, now)
                continue
            if alert.intent is SignalIntent.ENTRY and not self._entry_fresh(sent_at, now):
                # Explicit outcome: a stale entry is never later actionable, even if the
                # market data that would have been needed returns.
                self._expire_entry(rid, mid)
                continue
            if alert.intent is SignalIntent.ENTRY:
                if not eligible:
                    continue
                if self.single_entry:
                    if self.target_message_id is not None and mid != self.target_message_id:
                        continue
                    if self.acceptance_scope is not None and rid != self.acceptance_scope.revision_id:
                        continue
                    if (
                        self.authorized_symbol is not None
                        and (alert.underlying or "").upper() != self.authorized_symbol
                    ):
                        continue
                entries.append((rid, mid, alert))
            else:
                # SignalMatcher verifies delayed exits against durable ownership,
                # source lineage and the entry timestamp. Never promote old buys.
                followup_rev_ids.append(rid)

        return entries, followup_rev_ids, active


def record_entry_denial(db_path: Path, channel_id: int, revision_id: int,
                        message_id: int, now: datetime) -> None:
    """Persist a terminal local classification, without creating an actionable signal."""
    import sqlite3
    from contextlib import closing

    code = "UNATTENDED_APPROVAL_EXPIRED"
    with closing(sqlite3.connect(str(db_path), timeout=10)) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO signal_parser_decisions(revision_id,channel_id,message_id,"
            "intent,status,reason,signal_id,processed_at_utc) VALUES(?,?,?,'ENTRY','SKIPPED',?,NULL,?)",
            (revision_id, str(channel_id), message_id, code, now.isoformat()),
        )
        inserted = bool(db.execute("SELECT changes()").fetchone()[0])
    if inserted:
        log.info("entry_blocked", extra={"error_code": code})
        NotificationCenter(db_path).record("APPLICATION", code,
                                           source_key=f"revision:{revision_id}", at=now)


def block_recorded_entries(db_path: Path, channel_id: int, now: datetime) -> None:
    """An already parsed but unsubmitted entry cannot outlive the approval gap."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(str(db_path), timeout=10)) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO paper_engine_decisions(signal_id,outcome,reason,decided_at_utc) "
            "SELECT s.signal_id,'BLOCKED','UNATTENDED_APPROVAL_EXPIRED',? "
            "FROM option_signals s JOIN signal_metadata m ON m.signal_id=s.signal_id "
            "JOIN signal_parser_decisions p ON p.revision_id=m.first_revision_id "
            "WHERE m.channel_id=? AND p.intent='ENTRY' AND p.status='RECORDED' "
            "AND NOT EXISTS(SELECT 1 FROM order_intents o WHERE o.signal_id=s.signal_id) "
            "AND NOT EXISTS(SELECT 1 FROM signal_close_requests c WHERE c.signal_id=s.signal_id)",
            (now.isoformat(), str(channel_id)),
        )


def parse_while_offline(db_path: Path, channel_id: int, now: datetime, *,
                        entries_allowed: bool, max_age_seconds: int = 120) -> None:
    """Classify non-entry alerts locally during reconnect; never create order intents."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(str(db_path), timeout=10)) as db:
        rows = db.execute(
            "SELECT r.revision_id,r.message_id,e.body,r.telegram_sent_at_utc FROM telegram_message_revisions r "
            "JOIN raw_events e ON e.event_id=r.raw_event_id "
            "LEFT JOIN signal_parser_decisions p ON p.revision_id=r.revision_id "
            "WHERE r.channel_id=? AND p.revision_id IS NULL ORDER BY r.revision_id LIMIT 500",
            (str(channel_id),),
        ).fetchall()
    followups = []
    for rid, mid, body, sent_at in rows:
        if parse_message(body).intent is SignalIntent.ENTRY:
            if not entries_allowed:
                record_entry_denial(db_path, channel_id, rid, mid, now)
            else:
                try:
                    sent = datetime.fromisoformat(str(sent_at))
                    fresh = sent.utcoffset() is not None and 0 <= (now - sent).total_seconds() <= max_age_seconds
                except (TypeError, ValueError):
                    fresh = False
                if not fresh:
                    with closing(sqlite3.connect(str(db_path), timeout=10)) as db, db:
                        db.execute(
                            "INSERT OR IGNORE INTO signal_parser_decisions(revision_id,channel_id,message_id,"
                            "intent,status,reason,signal_id,processed_at_utc) "
                            "VALUES(?,?,?,'ENTRY','SKIPPED','ALERT_STALE_EXPIRED',NULL,?)",
                            (rid, str(channel_id), mid, now.isoformat()),
                        )
                    NotificationCenter(db_path).record("APPLICATION", "ALERT_STALE_EXPIRED",
                                                       source_key=f"live-dispatch:{rid}", severity="WARNING", at=now)
        else:
            followups.append(rid)
    if followups:
        SignalMatcher(db_path, channel_id).process_pending(limit=len(followups), revision_ids=followups)
    if not entries_allowed:
        block_recorded_entries(db_path, channel_id, now)
