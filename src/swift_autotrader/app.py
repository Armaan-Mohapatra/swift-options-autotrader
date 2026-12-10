"""Paper-only CLI: diagnostics, explicit listener, parser replay, SQLite migration."""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path

from swift_autotrader import __version__
from swift_autotrader.broker.mcp_local_auth import TokenReplaceError
from swift_autotrader.broker.session_lock import FileLockTimeout, SessionOwnerBusy
from swift_autotrader.config import ConfigurationError, Settings
from swift_autotrader.database.migrate import apply_migrations
from swift_autotrader.database.repository import TelegramStore
from swift_autotrader.logging_config import configure_logging
from swift_autotrader.signals.lineage import SignalMatcher
from swift_autotrader.telegram.client import start_listener


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="swift-autotrader")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("smoke", help="Side-effect-free health check")
    commands.add_parser("mvp-review", help="Offline MVP status; never starts workers or contacts broker")
    commands.add_parser("mvp-startup-check", help="Offline entrypoint and import check; never starts workers")
    commands.add_parser("config-check", help="Validate fail-closed settings")
    commands.add_parser("dry-run", help="Paper-only diagnostics; never place orders")
    commands.add_parser("migrate", help="Explicitly initialize/migrate local SQLite DB")
    commands.add_parser("telegram-health", help="Read local metadata without connecting")
    commands.add_parser("telegram-listen", help="Read-only authorized Telegram listener")
    replay = commands.add_parser("parse-replay", help="Classify stored events; no broker writes")
    replay.add_argument("--limit", type=int, default=500)
    commands.add_parser("parse-health", help="Read parser decision counts without connecting")
    commands.add_parser("paper-health", help="Read only simulated order/stop state")
    commands.add_parser("paper-pause", help="Prevent new paper entries")
    commands.add_parser("paper-resume", help="Resume paper entries unless emergency-stopped")
    commands.add_parser("paper-emergency-stop", help="Stop paper entries and cancel resting buys")
    report = commands.add_parser("paper-report", help="Read confirmed paper fills and P&L")
    report.add_argument("--fee-per-side-usd", default=None)
    history = commands.add_parser("paper-replay", help="Isolated quote-evidence historical replay")
    history.add_argument("--input", required=True)
    history.add_argument("--compare", action="store_true")
    dashboard = commands.add_parser("paper-dashboard", help="Local read-only dashboard")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8765)
    dashboard.add_argument("--fee-per-side-usd", default=None)
    commands.add_parser("paper-notify-scan", help="Queue local metadata-only alerts")
    diagnostics = commands.add_parser(
        "mcp-diagnostics", help="Robinhood MCP diagnostics; offline unless --connect"
    )
    diagnostics.add_argument("--connect", action="store_true", help="Local manual OAuth only")
    service = commands.add_parser(
        "paper-dispatch-service", help="Opt-in Windows PAPER read-only data worker"
    )
    service.add_argument("--root", required=True)
    live_cmd = commands.add_parser(
        "live-dispatch", help="Opt-in production LIVE options trading service"
    )
    live_cmd.add_argument("--root", required=True, help="Managed install root directory")
    live_cmd.add_argument("--once", action="store_true", help="Run a single live cycle and exit")
    live_cmd.add_argument(
        "--single-entry",
        action="store_true",
        help="Supervised single-trade acceptance: place at most 1 entry order, write stop marker, and halt",
    )
    live_cmd.add_argument("--authorized-symbol", default=None, help="Explicit underlying symbol authorized for single-entry execution")
    live_cmd.add_argument("--target-message-id", type=int, default=None, help="Explicit Telegram message ID authorized for single-entry execution")
    for name, text in (("entries-pause", "Block NEW entries now (kill switch ON)"),
                       ("entries-status", "Show whether entries are allowed or blocked"),
                       ("entries-resume", "Allow entries again (not after an emergency stop)"),
                       ("entries-flatten", "EMERGENCY: block entries and liquidate owned positions")):
        commands.add_parser(name, help=text)
    reset_cmd = commands.add_parser("entries-reset-emergency",
                                    help="Owner-only: clear an emergency stop (entries stay paused)")
    reset_cmd.add_argument("--i-confirm-manual-reset", action="store_true", required=True)
    commands.add_parser("live-journal-init", help="Create the empty live journal once")
    rehearsal = commands.add_parser(
        "live-rehearsal", help="Real MCP, writes forced off: log what would be sent")
    rehearsal.add_argument("--root", required=True)
    rehearsal.add_argument("--limit", type=int, default=50)
    paper_cycle = commands.add_parser("paper-cycle", help="Run one guarded local PAPER cycle")
    paper_cycle.add_argument("--confirm-simulation", action="store_true")
    enroll = commands.add_parser("telegram-enroll", help="Interactive Telegram MTProto session enrollment")
    enroll.add_argument("--phone", default=None, help="Phone number with country code")
    enroll.add_argument("--code", default=None, help="Verification login code")
    enroll.add_argument("--password", default=None, help="2FA cloud password")
    enroll.add_argument("--session-path", default=None, help="Destination session file path")
    enroll.add_argument("--channel-id", type=int, default=None, help="Channel ID to pre-warm")
    commands.add_parser("kill-switch-listener", help="Mobile emergency kill switch long-polling listener")
    supervisor_cmd = commands.add_parser("supervisor", help="Cross-platform daemon supervisor")
    supervisor_cmd.add_argument("--root", default=None, help="Managed install root directory")
    supervisor_cmd.add_argument("--once", action="store_true", help="Run a single worker check cycle and exit")
    supervisor_cmd.add_argument(
        "--single-entry",
        action="store_true",
        help="Run live supervisor in supervised single-entry mode",
    )
    supervisor_cmd.add_argument("--authorized-symbol", default=None, help="Explicit underlying symbol authorized for single-entry execution")
    supervisor_cmd.add_argument("--target-message-id", type=int, default=None, help="Explicit Telegram message ID authorized for single-entry execution")
    pin_cmd = commands.add_parser("pin-account", help="Pin confirmed Robinhood MCP account locally using Windows DPAPI")
    pin_cmd.add_argument("--root", required=True, help="Managed install root directory")
    pin_cmd.add_argument("--account-number", required=True, help="Confirmed Robinhood account number")
    activation = commands.add_parser(
        "live-activation-check", help="Read-only LIVE activation gates; trades nothing")
    activation.add_argument("--root", required=True)
    activation.add_argument("--candidate", required=True)
    activation.add_argument("--phase", choices=("pre", "post"), default="pre")
    activation_diff = commands.add_parser(
        "live-activation-diff", help="Show exact LIVE settings changes with values masked")
    activation_diff.add_argument("--root", required=True)
    activation_diff.add_argument("--candidate", required=True)
    activation_receipt = commands.add_parser(
        "live-activation-receipt", help="Write the owner receipt after local confirmation")
    activation_receipt.add_argument("--root", required=True)
    activation_receipt.add_argument("--candidate", required=True)
    activation_receipt.add_argument("--account-last4", required=True)
    activation_receipt.add_argument("--days", type=int, required=True)
    activation_apply = commands.add_parser(
        "live-activation-apply", help="Switch settings and manifest to LIVE after all gates pass")
    activation_apply.add_argument("--root", required=True)
    activation_apply.add_argument("--candidate", required=True)
    account_check = commands.add_parser(
        "live-account-check", help="Read-only broker check of the pinned account (get_accounts only)")
    account_check.add_argument("--root", required=True)
    status = commands.add_parser("live-status", help="All local activation gates, no network or writes")
    status.add_argument("--root", required=True)
    trace = commands.add_parser("message-trace", help="Read-only Telegram lifecycle metadata")
    trace.add_argument("--root", required=True)
    trace.add_argument("--last", type=int, default=20)
    args = parser.parse_args(argv)
    if args.command == "mvp-startup-check":
        from swift_autotrader.mvp_review import startup_check
        report = startup_check(frozenset(commands.choices))
        print(json.dumps(report, sort_keys=True))
        return 0 if report["offline_check_passed"] else 2
    if args.command == "mvp-review":
        from swift_autotrader.mvp_review import review_status
        print(json.dumps(review_status(frozenset(commands.choices)), sort_keys=True))
        return 0
    try:
        if args.command == "live-status":
            from datetime import UTC, datetime

            from swift_autotrader.live_activation import run_status_checks

            report = run_status_checks(Path(args.root), now=datetime.now(UTC))
            print(json.dumps(report, sort_keys=True))
            return 0 if report["passed"] else 2
        if args.command == "message-trace":
            from swift_autotrader.message_trace import message_trace

            print(json.dumps({"messages": message_trace(Path(args.root), last=args.last)},
                             sort_keys=True))
            return 0
        if args.command in {"entries-pause", "entries-status", "entries-resume", "entries-flatten",
                            "entries-reset-emergency",
                            "live-activation-check", "live-activation-diff",
                            "live-activation-receipt", "live-activation-apply",
                            "live-account-check"}:
            # Emergency entry controls must work even when the live service's
            # environment is malformed or its broker credentials have expired.
            # This command only reads/writes the explicitly selected SQLite DB.
            # Activation gates run BEFORE any LIVE environment exists, so they do not
            # load one either.
            config = Settings(db_path=Path(os.environ.get(
                "DB_PATH", "data/swift_autotrader.sqlite3")))
        else:
            config = Settings.from_env()
        configure_logging(config.log_level)
        if args.command == "smoke":
            payload = {"status": "OK", "version": __version__, "mode": "PAPER_ONLY"}
        elif args.command == "config-check":
            payload = {"status": "VALID", "configuration": config.public_summary()}
        elif args.command == "dry-run":
            payload = {
                "status": "DRY_RUN_ONLY",
                "mode": "PAPER_ONLY",
                "broker_writes_attempted": 0,
                "telegram_connections_attempted": 0,
                "orders_submitted": 0,
                "parser_implemented": True,
                "paper_execution_implemented": True,
                "paper_execution_mode": "SYNTHETIC_ONLY_WITH_EXPLICIT_PREFLIGHT",
                "configuration": config.public_summary(),
            }
        elif args.command == "mcp-diagnostics":
            if args.connect:
                from swift_autotrader.broker.mcp_local_auth import local_readonly_diagnostics
                payload = asyncio.run(local_readonly_diagnostics())
            else:
                from swift_autotrader.broker.mcp_transport import ROBINHOOD_MCP_ENDPOINT
                payload = {
                    "status": "REQUIRES_LOCAL_AUTH",
                    "endpoint": ROBINHOOD_MCP_ENDPOINT,
                    "sdk_available": importlib.util.find_spec("mcp") is not None,
                    "connection_attempted": False,
                    "real_broker_writes_enabled": False,
                }
        elif args.command in {"entries-pause", "entries-status", "entries-resume", "entries-flatten",
                            "entries-reset-emergency"}:
            from swift_autotrader import entry_control

            action = {"entries-pause": entry_control.pause_entries,
                      "entries-status": entry_control.entries_status,
                      "entries-resume": entry_control.resume_entries,
                      "entries-flatten": entry_control.request_flatten,
                      "entries-reset-emergency": lambda db: entry_control.reset_emergency_stop(
                          db, confirmed=args.i_confirm_manual_reset)}[args.command]
            payload = {"status": "ENTRY_CONTROL", "mode": "CONTROL_ONLY",
                       "live_account_ending": "", **action(config.db_path)}
        elif args.command == "live-activation-check":
            from datetime import UTC, datetime

            from swift_autotrader.live_activation import run_checks

            report = run_checks(Path(args.root), Path(args.candidate), phase=args.phase,
                                now=datetime.now(UTC))
            print(json.dumps(report, sort_keys=True))
            return 0 if report["passed"] else 2
        elif args.command == "live-activation-diff":
            from swift_autotrader.broker.mcp_local_auth import load_pinned_agentic_account
            from swift_autotrader.live_activation import load_candidate, settings_diff

            changes = settings_diff(Path(args.root), load_candidate(Path(args.candidate)))
            pinned = load_pinned_agentic_account(Path(args.root))
            payload = {"status": "DIFF", "account_ending": pinned.strip()[-4:], "changes": changes}
        elif args.command == "live-activation-apply":
            from swift_autotrader.live_activation import apply_live_config, load_candidate
            from swift_autotrader.live_service import validate_live_install_root

            root = validate_live_install_root(Path(args.root))
            payload = apply_live_config(root, load_candidate(Path(args.candidate)))
        elif args.command == "live-account-check":
            from swift_autotrader.live_activation import readonly_account_check

            try:
                report = asyncio.run(readonly_account_check(Path(args.root)))
            except (SessionOwnerBusy, FileLockTimeout, TokenReplaceError) as exc:
                report = {"passed": False, "reason": str(exc)}
            except Exception as exc:  # noqa: BLE001 - fail closed; report the class, never the text
                report = {"passed": False, "reason": type(exc).__name__}
            print(json.dumps(report, sort_keys=True))
            return 0 if report["passed"] else 2
        elif args.command == "live-activation-receipt":
            import hmac
            from datetime import UTC, datetime

            from swift_autotrader.broker.mcp_local_auth import load_pinned_agentic_account
            from swift_autotrader.live_activation import (
                account_ending_matches,
                build_receipt,
                load_candidate,
                write_receipt,
            )
            from swift_autotrader.live_service import validate_live_install_root

            root = validate_live_install_root(Path(args.root))
            candidate = load_candidate(Path(args.candidate))
            pinned = load_pinned_agentic_account(root)
            if not hmac.compare_digest(str(candidate.get("robinhood_mcp_account", "")).strip(),
                                       pinned.strip()):
                raise ConfigurationError("candidate account differs from the pinned account")
            if not account_ending_matches(pinned, args.account_last4):
                raise ConfigurationError("typed account ending does not match the pinned account")
            now = datetime.now(UTC)
            document = build_receipt(pinned, candidate, now, args.days)
            write_receipt(root, document, candidate, now)
            payload = {"status": "RECEIPT_WRITTEN", "expires_at": document["expires_at"],
                       "validity_days": args.days}
        elif args.command == "live-journal-init":
            from swift_autotrader.broker.live_broker import LiveBroker

            if config.live_journal_path is None:
                raise ConfigurationError("Set LIVE_JOURNAL_PATH first")
            LiveBroker.create_journal(config.live_journal_path)  # never overwrites
            payload = {"status": "LIVE_JOURNAL_CREATED"}
        elif args.command == "live-rehearsal":
            from swift_autotrader.paper_service import run_live_rehearsal
            results = run_live_rehearsal(config, Path(args.root), limit=args.limit)
            payload = {"status": "LIVE_REHEARSAL_COMPLETE", "real_broker_writes": 0,
                       "would_send": sum(r["status"] == "WOULD_SEND" for r in results),
                       "denied": sum(r["status"] == "DENIED" for r in results),
                       "results": results}
        elif args.command == "paper-dispatch-service":
            from swift_autotrader.paper_service import run_paper_service
            asyncio.run(run_paper_service(config, Path(args.root)))
            payload = {"status": "PAPER_DISPATCH_STOPPED", "real_broker_writes_enabled": False}
        elif args.command == "live-dispatch":
            from swift_autotrader.live_service import run_live_service

            asyncio.run(
                run_live_service(
                    config,
                    Path(args.root),
                    once=args.once,
                    single_entry=getattr(args, "single_entry", False),
                    authorized_symbol=getattr(args, "authorized_symbol", None),
                    target_message_id=getattr(args, "target_message_id", None),
                )
            )
            payload = {"status": "LIVE_DISPATCH_STOPPED", "real_broker_writes_enabled": config.allow_broker_writes}
        elif args.command == "paper-replay":
            from swift_autotrader.analytics.replay import replay_from_file

            payload = replay_from_file(Path(args.input), compare=args.compare)
        elif args.command == "paper-report":
            from swift_autotrader.analytics.metrics import CostModel, PaperAnalytics

            try:
                fee = Decimal(args.fee_per_side_usd) if args.fee_per_side_usd else None
            except InvalidOperation as exc:
                raise ValueError("invalid fee input") from exc
            payload = PaperAnalytics(
                config.db_path, costs=CostModel(fee_per_contract_side_usd=fee)
            ).snapshot()
        elif args.command == "paper-dashboard":
            from swift_autotrader.analytics.metrics import CostModel
            from swift_autotrader.dashboard.app import serve_local

            try:
                fee = Decimal(args.fee_per_side_usd) if args.fee_per_side_usd else None
            except InvalidOperation as exc:
                raise ValueError("invalid fee input") from exc
            serve_local(
                config.db_path, host=args.host, port=args.port,
                costs=CostModel(fee_per_contract_side_usd=fee),
            )
            payload = {"status": "DASHBOARD_STOPPED", "mode": config.mode}
        elif args.command == "paper-notify-scan":
            from swift_autotrader.notifications.alerts import NotificationCenter

            center = NotificationCenter(config.db_path)
            payload = {
                "status": "LOCAL_NOTIFICATION_SCAN",
                "mode": "PAPER_ONLY",
                "notifications_new": center.scan(),
                "pending_codes": [n.code for n in center.pending()],
            }
        elif args.command == "migrate":
            payload = {"status": "MIGRATED", "applied_versions": apply_migrations(config.db_path)}
        elif args.command == "telegram-health":
            if config.telegram_channel_id is None:
                raise ConfigurationError("Configure a Telegram channel ID for local health")
            payload = TelegramStore(config.db_path, config.telegram_channel_id).health()
        elif args.command in {"paper-health", "paper-pause", "paper-resume",
                              "paper-emergency-stop", "paper-cycle"}:
            # No catalog/real market adapter is created here. Entries always
            # fail instrument verification in this CLI until a future reviewed
            # read-only adapter is explicitly plugged into the engine.
            from swift_autotrader.broker.paper import PaperBroker
            from swift_autotrader.orders.engine import PaperOrderEngine
            from swift_autotrader.orders.exit_policy import ExitPolicy
            from swift_autotrader.orders.risk import PaperPreflight, RiskCeilings

            engine = PaperOrderEngine(
                config.db_path, PaperBroker(config.db_path),
                preflight=PaperPreflight(),
                limits=RiskCeilings.from_environment(),
                exit_policy=ExitPolicy.from_environment(),
            )
            if args.command == "paper-pause":
                engine.set_paused(True)
            elif args.command == "paper-resume":
                if engine.health()["emergency_stop"]:
                    raise ConfigurationError("Cannot resume while emergency stop is active")
                engine.set_paused(False)
            elif args.command == "paper-emergency-stop":
                engine.emergency_stop()
            elif args.command == "paper-cycle":
                if not args.confirm_simulation:
                    raise ConfigurationError("Explicit --confirm-simulation required")
                # No independently verified option catalog is configured here.
                # Never mark authenticated Swift signals BLOCKED just because a
                # diagnostic-only CLI was invoked with an empty preflight source.
                raise ConfigurationError(
                    "Paper cycle requires a verified instrument provider; "
                    "use the isolated synthetic test harness in Phase 3"
                )
            if args.command != "paper-cycle":
                payload = {"status": "PAPER_CONTROL", **engine.health()}
        elif args.command in {"parse-replay", "parse-health"}:
            if config.telegram_channel_id is None:
                raise ConfigurationError("Configure a single source channel ID to classify")
            matcher = SignalMatcher(config.db_path, config.telegram_channel_id)
            if args.command == "parse-replay":
                # No live instrument adapter exists in Phase 2. Entry-like events
                # are REVIEW_REQUIRED until contract existence is verified; do not
                # pretend a synthetic test catalog validates real options.
                outcomes = matcher.process_pending(limit=args.limit)
                payload = {
                    "status": "PARSER_REPLAY_COMPLETE",
                    "processed": len(outcomes),
                    "requires_review": sum(o.status == "REVIEW_REQUIRED" for o in outcomes),
                    "orders_submitted": 0,
                    "broker_writes_attempted": 0,
                    "catalog_validation": "UNAVAILABLE_REQUIRES_PHASE4",
                }
            else:
                payload = {"status": "PARSER_HEALTH", "decisions": matcher.statistics()}
        elif args.command == "telegram-enroll":
            from swift_autotrader.telegram.enrollment import enroll_telegram_session

            target_path = Path(args.session_path) if args.session_path else config.telegram_session_path
            asyncio.run(
                enroll_telegram_session(
                    phone=args.phone,
                    code=args.code,
                    password=args.password,
                    session_path=target_path,
                    channel_id=args.channel_id or config.telegram_channel_id,
                    settings=config,
                )
            )
            payload = {"status": "SESSION_ENROLLED", "session_path": str(target_path)}
        elif args.command == "kill-switch-listener":
            from swift_autotrader.notifications.kill_switch import run_kill_switch_listener

            run_kill_switch_listener(config)
            payload = {"status": "KILL_SWITCH_STOPPED"}
        elif args.command == "supervisor":
            from swift_autotrader.supervisor import run_supervisor

            root_path = Path(args.root) if args.root else Path.cwd()
            run_supervisor(
                root_path,
                config=config,
                once=args.once,
                single_entry=getattr(args, "single_entry", False),
                authorized_symbol=getattr(args, "authorized_symbol", None),
                target_message_id=getattr(args, "target_message_id", None),
            )
            payload = {"status": "SUPERVISOR_STOPPED"}
        elif args.command == "pin-account":
            from swift_autotrader.broker.mcp_local_auth import pin_agentic_account

            target_path = pin_agentic_account(Path(args.root), args.account_number)
            payload = {
                "status": "ACCOUNT_PINNED",
                "path": str(target_path),
                "account_length": len(args.account_number.strip()),
            }
        else:
            start_listener(config)
            payload = {"status": "LISTENER_STOPPED", "mode": config.mode}
        print(json.dumps(payload, sort_keys=True))
        return 0
    except KeyboardInterrupt:
        print(json.dumps({"status": "STOPPED", "reason": "INTERRUPTED"}), file=sys.stderr)
        return 130
    except (SessionOwnerBusy, FileLockTimeout, TokenReplaceError) as exc:
        # These types contain fixed metadata-only messages (no token or account values).
        print(json.dumps({"status": "ERROR", "reason": str(exc)}), file=sys.stderr)
        return 2
    except (ConfigurationError, OSError, ValueError, RuntimeError, sqlite3.DatabaseError) as exc:
        # Never print private Telegram content, tokens, channel IDs, or DB paths.
        print(json.dumps({"status": "ERROR", "reason": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
