"""Missed messages during downtime are backfilled read-only as RECOVERED (never tradable)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

from swift_autotrader.telegram.client import BACKFILL_LIMIT, backfill_missed
from swift_autotrader.telegram.events import EventKind, EventOrigin

CHANNEL = -1001234567890


def _msg(mid, text="SPY ALL OUT", reply=None):
    return SimpleNamespace(
        id=mid, date=datetime(2026, 12, 9, 15, 0, tzinfo=UTC), raw_text=text, edit_date=None,
        sender_id=7, reply_to=SimpleNamespace(reply_to_msg_id=reply) if reply else None,
    )


class FakeClient:
    def __init__(self, messages):
        self.messages = messages
        self.calls = []

    async def iter_messages(self, channel, *, min_id, reverse, limit):
        self.calls.append((channel, min_id, reverse, limit))
        for m in self.messages:
            if m.id > min_id:
                yield m


def test_backfill_ingests_only_messages_after_the_watermark_as_recovered():
    client = FakeClient([_msg(10), _msg(11, reply=9), _msg(12)])
    seen = []

    async def on_event(message):
        seen.append(message)

    count = asyncio.run(backfill_missed(client, "peer", CHANNEL, watermark=10, on_event=on_event))

    assert count == 2
    assert [m.message_id for m in seen] == [11, 12]
    assert all(m.origin is EventOrigin.RECOVERED and m.kind is EventKind.NEW for m in seen)
    assert seen[0].reply_to_message_id == 9 and seen[0].channel_id == CHANNEL
    assert client.calls == [("peer", 10, True, BACKFILL_LIMIT)]


def test_no_backfill_without_a_watermark():
    client = FakeClient([_msg(1)])

    async def on_event(message):
        raise AssertionError("first-ever connection must not replay channel history")

    assert asyncio.run(backfill_missed(client, "peer", CHANNEL, watermark=0, on_event=on_event)) == 0
    assert client.calls == []
