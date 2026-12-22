"""Tests for message batching (photo + consecutive text bursts)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from src.core.schemas import IncomingBundle
from src.ingestor.batcher import IncomingMessageItem, MessageBatcher


async def test_batcher_groups_image_and_text_one_second_apart() -> None:
    """Photo at t=0 + text at t=1s should merge into a single IncomingBundle."""
    queue: asyncio.Queue[IncomingBundle] = asyncio.Queue()
    batcher = MessageBatcher(queue, window_seconds=1.5)
    base_ts = datetime(2026, 12, 22, 15, 0, 0, tzinfo=UTC)

    await batcher.add_message(
        IncomingMessageItem(
            chat_id=-100111222333,
            channel_title="Canal Futbol PRO",
            message_id=101,
            grouped_id=555001,
            text="",
            image_path="/tmp/fake_ticket_101.jpg",
            has_media=True,
            media_type="photo",
            timestamp=base_ts,
        )
    )

    await asyncio.sleep(1.0)
    assert queue.empty(), "Bundle must not flush before the debounce window expires"

    await batcher.add_message(
        IncomingMessageItem(
            chat_id=-100111222333,
            channel_title="Canal Futbol PRO",
            message_id=102,
            grouped_id=None,
            text="Stake 2% — Casa Betano",
            image_path=None,
            has_media=False,
            media_type=None,
            timestamp=base_ts + timedelta(seconds=1),
        )
    )

    bundle = await asyncio.wait_for(queue.get(), timeout=3.0)
    assert queue.empty()
    assert bundle.chat_id == -100111222333
    assert bundle.channel_title == "Canal Futbol PRO"
    assert bundle.message_ids == [101, 102]
    assert bundle.grouped_id == 555001
    assert bundle.image_paths == ["/tmp/fake_ticket_101.jpg"]
    assert bundle.text == "Stake 2% — Casa Betano"
    assert bundle.has_media is True
    assert bundle.has_images is True
    assert bundle.media_types == ["photo"]
    assert bundle.timestamp == base_ts

    await batcher.stop()


async def test_batcher_isolates_distinct_chats() -> None:
    """Messages from different chat_ids must flush into separate bundles."""
    queue: asyncio.Queue[IncomingBundle] = asyncio.Queue()
    batcher = MessageBatcher(queue, window_seconds=0.3)
    ts = datetime(2026, 12, 22, 16, 0, 0, tzinfo=UTC)

    await batcher.add_message(
        IncomingMessageItem(
            chat_id=-1001,
            channel_title="Canal A",
            message_id=1,
            text="Real Madrid vs Sevilla @1.90",
            timestamp=ts,
        )
    )
    await batcher.add_message(
        IncomingMessageItem(
            chat_id=-1002,
            channel_title="Canal B",
            message_id=2,
            text="Lakers vs Celtics +4.5 @1.85",
            timestamp=ts,
        )
    )

    first = await asyncio.wait_for(queue.get(), timeout=2.0)
    second = await asyncio.wait_for(queue.get(), timeout=2.0)
    assert {first.chat_id, second.chat_id} == {-1001, -1002}
    assert first.text != second.text

    await batcher.stop()


async def test_batcher_flush_all_emits_immediately() -> None:
    """flush_all() should emit pending buffers right away without waiting."""
    queue: asyncio.Queue[IncomingBundle] = asyncio.Queue()
    batcher = MessageBatcher(queue, window_seconds=30.0)
    ts = datetime(2026, 12, 22, 17, 0, 0, tzinfo=UTC)

    await batcher.add_message(
        IncomingMessageItem(
            chat_id=-1009,
            channel_title="Canal Rápido",
            message_id=10,
            text="Parte 1",
            timestamp=ts,
        )
    )
    await batcher.add_message(
        IncomingMessageItem(
            chat_id=-1009,
            channel_title="Canal Rápido",
            message_id=11,
            text="Parte 2",
            timestamp=ts + timedelta(seconds=1),
        )
    )

    flushed = await batcher.flush_all()
    assert len(flushed) == 1
    assert flushed[0].text == "Parte 1\nParte 2"
    assert flushed[0].message_ids == [10, 11]
    assert queue.qsize() == 1

    await batcher.stop()
