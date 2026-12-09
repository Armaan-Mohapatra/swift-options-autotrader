"""Owner trading rules (2026-12-09): $999 per contract, $9,999 aggregate, $750 live daily loss."""
from __future__ import annotations

import inspect
from datetime import date
from decimal import Decimal

import pytest

from swift_autotrader import live_dispatch, risk_limits
from swift_autotrader.config import ConfigurationError, Settings
from swift_autotrader.orders.risk import Preflight, RiskCeilings, rejection_reason
from swift_autotrader.signals.identity import OptionContract, OptionRight

SPY = OptionContract("SPY", OptionRight.CALL, Decimal("680"), date(2026, 12, 18))
PREFLIGHT = Preflight(
    instrument_verified=True, options_permission=True, market_session_open=True,
    available_buying_power_usd=Decimal("100000"), premium_tick=Decimal("0.01"), contract=SPY,
)


def _check(limit: str, outstanding: str = "0") -> str | None:
    ceilings = RiskCeilings(premium_per_signal_usd=Decimal("999"), daily_net_loss_usd=None)
    return rejection_reason(
        SPY, Decimal(limit), 1, ceilings, PREFLIGHT,
        outstanding_usd=Decimal(outstanding), active_signals=0,
    )


def test_premium_ceiling_999_exact_boundary():
    assert _check("9.99") is None  # $999.00 exactly
    assert _check("10.00") == "SIGNAL_PREMIUM_CAP_EXCEEDED"  # $1000


def test_aggregate_exposure_ceiling_is_9999_by_default():
    assert Decimal("9999") == risk_limits.AGGREGATE_EXPOSURE_CEILING_USD
    assert RiskCeilings().total_exposure_usd == Decimal("9999")


def test_aggregate_exposure_exact_boundary():
    ceilings_default = RiskCeilings(premium_per_signal_usd=Decimal("999"), daily_net_loss_usd=None)
    assert ceilings_default.total_exposure_usd == Decimal("9999")
    assert _check("9.99", outstanding="9000") is None  # 9000 + 999 == 9999
    assert _check("9.99", outstanding="9000.01") == "TOTAL_EXPOSURE_CAP_EXCEEDED"


def test_aggregate_exposure_cannot_be_configured_above_ceiling():
    with pytest.raises(ValueError):
        RiskCeilings(total_exposure_usd=Decimal("9999.01")).require_approved_limits()
    RiskCeilings(total_exposure_usd=Decimal("9999")).require_approved_limits()
    # None is only reachable by the owner's explicit "off" (see test_owner_can_switch_limits_off).
    RiskCeilings(total_exposure_usd=None).require_approved_limits()


def _live_env(tmp_path, **extra):
    session = tmp_path / "valid.session"
    session.write_bytes(b"dummy session bytes")
    env = {
        "PAPER_ONLY": "false", "LIVE_ENABLED": "true", "ALLOW_BROKER_WRITES": "true",
        "MAX_PREMIUM_PER_SIGNAL_USD": "999", "BROKER_BACKEND": "robinhood_mcp",
        "ROBINHOOD_MCP_ACCOUNT": "RH_ACC_123456", "TELEGRAM_ENABLED": "true",
        "SWIFT_TELEGRAM_CHANNEL_ID": "-1001234567890", "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": "0123456789abcdef0123456789abcdef",
        "TELEGRAM_SESSION_PATH": str(session.resolve()),
        "LIVE_JOURNAL_PATH": str((tmp_path / "live_journal.sqlite3").resolve()),
    }
    env.update(extra)
    return env


def test_settings_default_and_max_exposure(tmp_path):
    assert Settings.from_env(_live_env(tmp_path)).max_total_exposure_usd == Decimal("9999")
    with pytest.raises(ConfigurationError):
        Settings.from_env(_live_env(tmp_path, MAX_TOTAL_EXPOSURE_USD="9999.01"))
    lower = Settings.from_env(_live_env(tmp_path, MAX_TOTAL_EXPOSURE_USD="5000"))
    assert lower.max_total_exposure_usd == Decimal("5000")


def test_live_daily_loss_policy_is_750_stop_by_default(tmp_path):
    settings = Settings.from_env(_live_env(tmp_path))
    assert settings.live_daily_loss_limit_usd == Decimal("750")
    assert settings.public_summary()["daily_loss_policy"] == "DAILY_LOSS_STOP_USD_750"
    assert risk_limits.LIVE_DAILY_LOSS_POLICY == "DAILY_LOSS_STOP_USD_750"


def test_live_daily_loss_can_be_lowered_never_raised(tmp_path):
    lower = Settings.from_env(_live_env(tmp_path, LIVE_DAILY_LOSS_LIMIT_USD="500"))
    assert lower.live_daily_loss_limit_usd == Decimal("500")
    for bad in ("750.01", "0", "-1", "NaN", "1000"):
        with pytest.raises(ConfigurationError):
            Settings.from_env(_live_env(tmp_path, LIVE_DAILY_LOSS_LIMIT_USD=bad))


def test_owner_can_switch_limits_off_explicitly(tmp_path):
    off = Settings.from_env(_live_env(
        tmp_path, LIVE_DAILY_LOSS_LIMIT_USD="off", LIVE_TOTAL_EXPOSURE_USD="OFF"))
    assert off.live_daily_loss_limit_usd is None and off.max_total_exposure_usd is None
    assert off.public_summary()["daily_loss_policy"] == "NO_DAILY_LOSS_STOP"


def test_live_dispatcher_wires_configured_loss_latch_into_live_broker():
    source = inspect.getsource(live_dispatch.LiveDispatcher)
    assert "loss_limit=None" not in source
    assert "loss_limit=settings.live_daily_loss_limit_usd" in source
