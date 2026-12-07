"""Read-failure observation and bounded session recovery state.

This proxy never retries a call, especially a write. The service alone owns
the transport lifecycle and only replaces sessions between dispatch cycles.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping

from swift_autotrader.broker.robinhood_mcp import READ_TOOLS, WRITE_TOOLS, _data

log = logging.getLogger(__name__)


class BrokerReauthRequired(RuntimeError):
    """The official OAuth flow requires the operator; never open a browser here."""


class BrokerReconnectRequired(RuntimeError):
    """The current session is no longer usable."""


class BrokerReconciliationRequired(RuntimeError):
    """Durable orders could not be verified through the replacement session."""


def exception_metadata(exc: BaseException) -> tuple[str, int | None]:
    """Classify using types and structured attributes only, never exception text."""
    pending = [exc]
    seen = set()
    code, status = "BROKER_READ_FAILED", None
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        raw = getattr(item, "error", None)
        if isinstance(raw, Mapping):
            raw = raw.get("error")
        raw_code = getattr(item, "code", None)
        response = getattr(item, "response", None)
        if raw is None and response is not None and getattr(response, "status_code", None) == 400:
            # OAuth token rejection is a structured response, not a log message.
            try:
                payload = response.json()
                if isinstance(payload, Mapping) and payload.get("error") == "invalid_grant":
                    raw = "invalid_grant"
            except (AttributeError, TypeError, ValueError):
                pass
        if raw == "invalid_grant" or raw_code == "invalid_grant" or isinstance(item, BrokerReauthRequired):
            return "BROKER_REAUTH_REQUIRED", status
        http = getattr(item, "status_code", None)
        if http is None:
            http = getattr(getattr(item, "response", None), "status_code", None)
        if type(http) is int and 100 <= http <= 599:
            status = http
            if http in {401, 403}:
                code = "BROKER_AUTH_FAILED"
            elif http == 429 and code == "BROKER_READ_FAILED":
                code = "BROKER_RATE_LIMITED"
            elif http >= 500 and code == "BROKER_READ_FAILED":
                code = "BROKER_TRANSPORT_FAILED"
        if code == "BROKER_READ_FAILED" and (
            isinstance(item, (ConnectionError, TimeoutError, BrokerReconnectRequired))
            or type(item).__name__ in {"ConnectError", "ReadError", "WriteError", "NetworkError",
                                      "RemoteProtocolError", "ConnectTimeout", "ReadTimeout",
                                      "PoolTimeout", "ClosedResourceError", "BrokenResourceError",
                                      "EndOfStream", "MCPTransportUnavailable"}
        ):
            code = "BROKER_TRANSPORT_FAILED"
        if isinstance(item, BaseExceptionGroup):
            pending.extend(item.exceptions)
        for next_exc in (item.__cause__, item.__context__):
            if next_exc is not None:
                pending.append(next_exc)
    return code, status


def retry_delay(attempt: int) -> float:
    """5, 10, 20, ... seconds, capped at five minutes."""
    return min(300.0, 5.0 * 2 ** min(max(attempt, 0), 6))


class ObservedMCPClient:
    def __init__(self, inner):
        self.inner = inner
        self.failed_reads = 0
        self.failed_cycles = 0
        self.needs_reconnect = False
        self.reauth_required = False
        self.writes_ready = False

    def failure(self, exc: BaseException, *, read: bool = True) -> None:
        code, status = exception_metadata(exc)
        if read:
            self.failed_reads += 1
        if code == "BROKER_REAUTH_REQUIRED":
            self.reauth_required = True
        if code in {"BROKER_AUTH_FAILED", "BROKER_TRANSPORT_FAILED", "BROKER_REAUTH_REQUIRED"} or self.failed_reads >= 3:
            self.needs_reconnect = True
            self.writes_ready = False
        log.warning("broker_read_failed" if read else "broker_write_outcome_unknown",
                    exc_info=(type(exc), exc, exc.__traceback__),
                    extra={"error_code": code, "http_status": status})

    def cycle(self, failure_code: str | None) -> None:
        if failure_code in {"MARKET_BROKER_READ_FAILED", "MARKET_DATA_TIMEOUT"}:
            self.failed_cycles += 1
            if self.failed_cycles >= 3:
                self.needs_reconnect = True
                self.writes_ready = False
        else:
            self.failed_cycles = 0

    def require_connected(self) -> None:
        if self.reauth_required:
            raise BrokerReauthRequired("Operator authorization required")
        if self.needs_reconnect:
            raise BrokerReconnectRequired("Session recovery required")

    async def list_tools(self):
        self.require_connected()
        try:
            return await self.inner.list_tools()
        except Exception as exc:
            self.failure(exc)
            raise

    async def call_tool(self, name, arguments):
        self.require_connected()
        if name in WRITE_TOOLS and not self.writes_ready:
            raise BrokerReconciliationRequired("Writes refused before session reconciliation")
        try:
            result = await self.inner.call_tool(name, arguments)
            if name in READ_TOOLS:
                _data(result)  # detect structured MCP tool errors without exposing content
                self.failed_reads = 0
            return result
        except Exception as exc:
            self.failure(exc, read=name not in WRITE_TOOLS)
            raise
