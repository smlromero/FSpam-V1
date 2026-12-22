"""Async per-chat debounce batcher that merges burst messages into bundles."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime

from pydantic import BaseModel

from src.core.schemas import IncomingBundle

logger = logging.getLogger(__name__)


class IncomingMessageItem(BaseModel):
    """Single incoming Telegram message awaiting per-chat batching."""

    chat_id: int
    channel_title: str
    message_id: int
    grouped_id: int | None = None
    text: str = ""
    image_path: str | None = None
    has_media: bool = False
    media_type: str | None = None
    timestamp: datetime


class MessageBatcher:
    """Buffers rapid consecutive messages per chat and emits `IncomingBundle`s."""

    def __init__(
        self,
        output_queue: asyncio.Queue[IncomingBundle],
        window_seconds: float = 8.0,
        max_window_seconds: float | None = None,
    ) -> None:
        self.output_queue = output_queue
        self.window_seconds = window_seconds
        if max_window_seconds is None:
            self.max_window_seconds = max(window_seconds * 3.0, window_seconds)
        else:
            self.max_window_seconds = max_window_seconds

        self._buffers: dict[int, list[IncomingMessageItem]] = {}
        self._first_item_at: dict[int, float] = {}
        self._timers: dict[int, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    async def add_message(self, item: IncomingMessageItem) -> None:
        """Append a message to its chat buffer and schedule or reset its flush timer."""
        chat_id = item.chat_id
        bundle_to_emit: IncomingBundle | None = None
        old_timer: asyncio.Task[None] | None = None
        current = asyncio.current_task()

        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()

            if chat_id not in self._buffers or not self._buffers[chat_id]:
                self._buffers[chat_id] = []
                self._first_item_at[chat_id] = now

            self._buffers[chat_id].append(item)

            prev = self._timers.pop(chat_id, None)
            if prev is not None and prev is not current and not prev.done():
                old_timer = prev

            if self.window_seconds <= 0.0:
                bundle_to_emit = self._pop_bundle_unlocked(chat_id)
            else:
                elapsed = now - self._first_item_at[chat_id]
                remaining_cap = self.max_window_seconds - elapsed
                delay = min(self.window_seconds, max(0.0, remaining_cap))
                if delay <= 0.0:
                    bundle_to_emit = self._pop_bundle_unlocked(chat_id)
                else:
                    self._timers[chat_id] = loop.create_task(
                        self._delayed_flush(chat_id, delay)
                    )

        if old_timer is not None:
            old_timer.cancel()

        if bundle_to_emit is not None:
            await self._emit_bundle(bundle_to_emit)

    async def flush_chat(self, chat_id: int) -> IncomingBundle | None:
        """Flush buffered messages for a single chat immediately."""
        current = asyncio.current_task()
        timer_to_cancel: asyncio.Task[None] | None = None

        async with self._lock:
            timer = self._timers.pop(chat_id, None)
            if timer is not None and timer is not current and not timer.done():
                timer_to_cancel = timer
            bundle = self._pop_bundle_unlocked(chat_id)

        if timer_to_cancel is not None:
            timer_to_cancel.cancel()
            with suppress(asyncio.CancelledError):
                await timer_to_cancel

        if bundle is not None:
            await self._emit_bundle(bundle)
        return bundle

    async def flush_all(self) -> list[IncomingBundle]:
        """Flush all chats currently holding buffered messages or timers."""
        async with self._lock:
            chat_ids = list(dict.fromkeys([*self._buffers.keys(), *self._timers.keys()]))

        bundles: list[IncomingBundle] = []
        for chat_id in chat_ids:
            bundle = await self.flush_chat(chat_id)
            if bundle is not None:
                bundles.append(bundle)
        return bundles

    async def stop(self) -> None:
        """Cancel all pending debounce timers and flush remaining buffered items."""
        current = asyncio.current_task()
        async with self._lock:
            timers = [
                task
                for task in self._timers.values()
                if task is not current and not task.done()
            ]
            self._timers.clear()

        for task in timers:
            task.cancel()
        for task in timers:
            with suppress(asyncio.CancelledError):
                await task

        await self.flush_all()

    async def _delayed_flush(self, chat_id: int, delay: float) -> None:
        """Wait for the debounce delay and emit the bundle if still active."""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        current = asyncio.current_task()
        async with self._lock:
            if self._timers.get(chat_id) is not current:
                return
            self._timers.pop(chat_id, None)
            bundle = self._pop_bundle_unlocked(chat_id)

        if bundle is not None:
            await self._emit_bundle(bundle)

    def _pop_bundle_unlocked(self, chat_id: int) -> IncomingBundle | None:
        """Build and remove the merged `IncomingBundle` for `chat_id` (lock held)."""
        items = self._buffers.pop(chat_id, None)
        self._first_item_at.pop(chat_id, None)
        if not items:
            return None

        ordered = sorted(items, key=lambda item: item.message_id)
        text = "\n".join(item.text.strip() for item in ordered if item.text.strip())
        image_paths = [item.image_path for item in ordered if item.image_path]
        message_ids = [item.message_id for item in ordered]
        grouped_id = next(
            (item.grouped_id for item in ordered if item.grouped_id is not None),
            None,
        )
        media_types = list(
            dict.fromkeys(item.media_type for item in ordered if item.media_type)
        )
        has_media = any(item.has_media or bool(item.image_path) for item in ordered)

        return IncomingBundle(
            chat_id=chat_id,
            channel_title=ordered[0].channel_title,
            message_ids=message_ids,
            grouped_id=grouped_id,
            text=text,
            image_paths=image_paths,
            has_media=has_media,
            media_types=media_types,
            timestamp=ordered[0].timestamp,
        )

    async def _emit_bundle(self, bundle: IncomingBundle) -> None:
        """Enqueue a finalized bundle and emit a debug log."""
        await self.output_queue.put(bundle)
        logger.debug(
            "Flushed bundle chat_id=%s message_ids=%s images=%d media_types=%s",
            bundle.chat_id,
            bundle.message_ids,
            len(bundle.image_paths),
            bundle.media_types,
        )
