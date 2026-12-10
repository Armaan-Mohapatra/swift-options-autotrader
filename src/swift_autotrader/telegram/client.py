"""Optional Telethon 1.45 MTProto adapter, receive-only and channel-filtered.

Requires a pre-authorized local *.session file. Never calls start(), login,
send_message() or download_media(). It may inspect read-only dialog metadata only
to resolve the configured private-channel peer when the session cache lacks it.
After a reconnect it reads (iter_messages) only the designated channel's messages
newer than the stored watermark, bounded by BACKFILL_LIMIT, and stores them as
RECOVERED: recovered history is never tradable (repository: RECOVERED_HISTORY); it
only lets a missed exit raise an alarm. Auto-reconnect is disabled and the outer
supervisor starts a fresh connection-epoch freshness fence.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from swift_autotrader.config import Settings
from swift_autotrader.database.repository import TelegramStore
from swift_autotrader.telegram.events import EventKind, EventOrigin, TelegramMessage, utc
from swift_autotrader.telegram.listener import TelegramListener
from swift_autotrader.telegram.reconnect import is_fatal_auth_error, with_reconnect


class LocalAuthorizationRequired(RuntimeError):
    """No enrolled local Telegram session or unavailable Swift channel."""


def normalize_telethon_event(event: Any, kind: EventKind) -> TelegramMessage:
    msg = event.message
    reply = getattr(msg, "reply_to", None)
    reply_id = getattr(reply, "reply_to_msg_id", None) if reply is not None else None
    return TelegramMessage(
        channel_id=int(event.chat_id),
        message_id=int(msg.id),
        sent_at_utc=msg.date,
        received_at_utc=datetime.now(UTC),
        body=msg.raw_text or "",
        kind=kind,
        edited_at_utc=msg.edit_date if kind is EventKind.EDIT else None,
        author_id=int(msg.sender_id) if msg.sender_id is not None else None,
        reply_to_message_id=int(reply_id) if reply_id is not None else None,
    )


BACKFILL_LIMIT = 200


async def backfill_missed(
    client: Any, channel: Any, channel_id: int, *, watermark: int,
    on_event: Callable[[TelegramMessage], Awaitable[None]],
) -> int:
    """Read messages missed while disconnected; deliver them as RECOVERED (never tradable)."""
    if watermark <= 0:  # first-ever connection: never replay channel history
        return 0
    count = 0
    async for msg in client.iter_messages(channel, min_id=watermark, reverse=True,
                                          limit=BACKFILL_LIMIT):
        event = SimpleNamespace(message=msg, chat_id=channel_id)
        await on_event(replace(normalize_telethon_event(event, EventKind.NEW),
                               origin=EventOrigin.RECOVERED))
        count += 1
    return count


class TelethonSource:
    def __init__(self, settings: Settings, store: TelegramStore | None = None) -> None:
        if not settings.telegram_enabled:
            raise ValueError("Enable authorized Telegram ingestion in local settings first")
        self.settings = settings
        self.store = store

    async def listen(
        self, on_event: Callable[[TelegramMessage], Awaitable[None]]
    ) -> None:
        try:
            from telethon import TelegramClient, events
        except ImportError as exc:
            raise RuntimeError("Install the pinned telegram extra before listening") from exc

        cfg = self.settings
        assert cfg.telegram_api_id is not None
        assert cfg.telegram_session_path is not None
        assert cfg.telegram_channel_id is not None
        client = TelegramClient(
            str(cfg.telegram_session_path),
            cfg.telegram_api_id,
            cfg.telegram_api_hash,
            catch_up=False,
            auto_reconnect=False,
            connection_retries=3,
            retry_delay=2,
            request_retries=3,
            timeout=10,
        )
        try:
            await asyncio.wait_for(client.connect(), timeout=25)
            if not await asyncio.wait_for(client.is_user_authorized(), timeout=15):
                raise LocalAuthorizationRequired("Authorized user session is missing")
            try:
                channel = await asyncio.wait_for(
                    client.get_entity(cfg.telegram_channel_id), timeout=15
                )
            except (ValueError, LookupError):
                # Cache may not contain a newly joined private channel yet.
                # Read dialog metadata only to resolve the designated peer;
                # never fetch histories or persist other chats.
                channel = None
                async for dialog in client.iter_dialogs():
                    if int(dialog.id) == cfg.telegram_channel_id:
                        channel = dialog.entity
                        break
                if channel is None:
                    raise LocalAuthorizationRequired("Configured channel unavailable") from None

            from telethon import utils

            if int(utils.get_peer_id(channel)) != cfg.telegram_channel_id:
                raise LocalAuthorizationRequired("Configured channel identity mismatch")

            ready_at = datetime.now(UTC)
            failure: BaseException | None = None

            async def dispatch(event: Any, kind: EventKind) -> None:
                nonlocal failure
                if int(event.chat_id or 0) != cfg.telegram_channel_id:
                    return
                try:
                    incoming = normalize_telethon_event(event, kind)
                    if utc(incoming.sent_at_utc) < ready_at:
                        incoming = replace(incoming, origin=EventOrigin.RECOVERED)
                    await on_event(incoming)
                except Exception as exc:
                    failure = exc
                    asyncio.create_task(client.disconnect())

            @client.on(events.NewMessage(chats=[channel]))
            async def on_new(event: Any) -> None:
                await dispatch(event, EventKind.NEW)

            @client.on(events.MessageEdited(chats=[channel]))
            async def on_edited(event: Any) -> None:
                await dispatch(event, EventKind.EDIT)

            if self.store is not None:
                watermark = int(self.store.health().get("max_observed_message_id") or 0)
                recovered = await asyncio.wait_for(backfill_missed(
                    client, channel, cfg.telegram_channel_id, watermark=watermark,
                    on_event=on_event), timeout=60)
                if recovered:
                    logging.getLogger("swift_autotrader.telegram").warning(
                        "telegram_backfill_recovered", extra={"safe": {"attempt": recovered}})
                self.store.mark_health("CONNECTED", at=ready_at)
            logging.getLogger("swift_autotrader.telegram").info("source_verified")
            await client.run_until_disconnected()
            if failure is not None:
                raise RuntimeError("Telegram ingestion failed and source disconnected") from failure
            raise ConnectionError("Telegram connection ended")
        finally:
            await client.disconnect()


def park_worker(alert_message: str = "Operator re-enrollment required") -> None:
    """Park worker cleanly with logged actionable alert to avoid tight crash-looping."""
    logging.getLogger("swift_autotrader.telegram").critical("%s", alert_message)
    try:
        while True:
            time.sleep(3600)
    except (KeyboardInterrupt, SystemExit):
        return


def start_listener(settings: Settings, *, park_on_auth_failure: bool = True) -> None:
    """Only local, explicitly enabled users can initiate a read-only connection."""
    if not settings.telegram_enabled or settings.telegram_channel_id is None:
        raise LocalAuthorizationRequired("Telegram listener has not been locally enabled")
    store = TelegramStore(settings.db_path, settings.telegram_channel_id)
    if store.health()["status"] == "NOT_INITIALIZED":
        raise RuntimeError("Run migrate before enabling Telegram listener")

    async def run_once() -> None:
        listener = TelegramListener(
            store,
            channel_id=settings.telegram_channel_id,
            capacity=settings.telegram_queue_capacity,
            max_live_age_seconds=settings.telegram_max_live_age_seconds,
            started_at_utc=datetime.now(UTC),
        )
        await listener.run(TelethonSource(settings, store=store))

    async def supervised() -> None:
        await with_reconnect(
            run_once,
            attempts=settings.telegram_reconnect_attempts,
            jitter=True,
        )

    try:
        asyncio.run(supervised())
    except Exception as exc:
        if is_fatal_auth_error(exc):
            logging.getLogger("swift_autotrader.telegram").critical(
                "Operator re-enrollment required: %s", exc
            )
            if park_on_auth_failure:
                park_worker(f"Operator re-enrollment required: {exc}")
                return
        raise
