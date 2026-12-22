"""Strictly passive, read-only Telethon MTProto listener for monitored channels."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telethon import TelegramClient, events

from src.core.config import ChannelConfig, Settings
from src.core.schemas import IncomingBundle
from src.ingestor.batcher import IncomingMessageItem, MessageBatcher

logger = logging.getLogger(__name__)

_IMAGE_MIME_EXTENSIONS: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def cleanup_bundle_media(bundle: IncomingBundle) -> int:
    """Safely delete temporary downloaded image files belonging to a bundle."""
    deleted = 0
    for raw_path in bundle.image_paths:
        path = Path(raw_path)
        try:
            path.unlink()
            deleted += 1
        except FileNotFoundError:
            continue
        except OSError:
            logger.warning("Failed to remove temporary media file: %s", path, exc_info=True)
    return deleted


def _is_sticker_document(document: Any) -> bool:
    """Return True if a Telethon document represents a static or animated sticker."""
    mime_type = getattr(document, "mime_type", None)
    if isinstance(mime_type, str) and mime_type.lower() == "application/x-tgsticker":
        return True

    attributes = getattr(document, "attributes", None)
    if isinstance(attributes, (list, tuple)):
        for attr in attributes:
            if type(attr).__name__ == "DocumentAttributeSticker":
                return True
    return False


def _image_suffix_for_document(document: Any) -> str:
    """Infer a safe file extension for an image document."""
    mime_type = getattr(document, "mime_type", None)
    if isinstance(mime_type, str):
        mime_lower = mime_type.lower()
        if mime_lower in _IMAGE_MIME_EXTENSIONS:
            return _IMAGE_MIME_EXTENSIONS[mime_lower]
        guessed = mimetypes.guess_extension(mime_lower)
        if guessed:
            return ".jpg" if guessed == ".jpe" else guessed
    return ".jpg"


def classify_message_media(message: Any) -> tuple[bool, bool, str | None, str]:
    """Inspect a Telethon message and classify its media without downloading it.

    Returns `(is_downloadable_image, has_media, media_type, image_suffix)`.
    """
    sticker = getattr(message, "sticker", None)
    if sticker:
        return (False, True, "sticker", ".jpg")

    photo = getattr(message, "photo", None)
    if photo:
        return (True, True, "photo", ".jpg")

    if getattr(message, "voice", None):
        return (False, True, "voice", ".jpg")

    if getattr(message, "audio", None):
        return (False, True, "audio", ".jpg")

    if getattr(message, "video", None):
        return (False, True, "video", ".jpg")

    document = getattr(message, "document", None)
    if not document:
        media = getattr(message, "media", None)
        if media is not None:
            media_cls = type(media).__name__
            if media_cls == "MessageMediaPhoto":
                return (True, True, "photo", ".jpg")
            if media_cls == "MessageMediaDocument":
                document = getattr(media, "document", None)
            elif media_cls == "MessageMediaWebPage":
                return (False, False, None, ".jpg")
            else:
                return (False, True, None, ".jpg")

    if document:
        if _is_sticker_document(document):
            return (False, True, "sticker", ".jpg")

        mime_type = getattr(document, "mime_type", None)
        if isinstance(mime_type, str):
            mime_lower = mime_type.lower()
            if mime_lower.startswith("image/"):
                return (True, True, "image", _image_suffix_for_document(document))
            if mime_lower.startswith("video/"):
                return (False, True, "video", ".jpg")
            if mime_lower.startswith("audio/"):
                return (False, True, "audio", ".jpg")

        return (False, True, "document", ".jpg")

    return (False, False, None, ".jpg")


def _extract_message_text(message: Any) -> str:
    """Extract plain text content from a Telethon message or mock event."""
    for attr in ("raw_text", "message", "text"):
        value = getattr(message, attr, None)
        if isinstance(value, str) and value:
            return value
    return ""


def _extract_timestamp(message: Any) -> datetime:
    """Return a timezone-aware message timestamp, defaulting to UTC now."""
    raw_date = getattr(message, "date", None)
    if isinstance(raw_date, datetime):
        if raw_date.tzinfo is None:
            return raw_date.replace(tzinfo=UTC)
        return raw_date
    return datetime.now(UTC)


class ReadOnlyTelegramListener:
    """Passive MTProto listener that ONLY reacts to new messages in enabled chats.

    This listener never sends messages and never queries historical messages.
    """

    def __init__(
        self,
        settings: Settings,
        batcher: MessageBatcher,
        channels: list[ChannelConfig],
        client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.batcher = batcher
        self.channels = list(channels)
        self.client = client
        self._active_channels: dict[int, str] = {
            ch.telegram_chat_id: ch.title for ch in self.channels if ch.enabled
        }
        self._stop_event = asyncio.Event()
        self._handler_registered = False

    async def handle_new_message(self, event: Any) -> None:
        """Process a single incoming `NewMessage` event into the message batcher."""
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None or chat_id not in self._active_channels:
            return

        message = getattr(event, "message", None)
        if message is None:
            return

        message_id = int(getattr(message, "id", 0) or 0)
        raw_grouped_id = getattr(message, "grouped_id", None)
        grouped_id = (
            raw_grouped_id
            if isinstance(raw_grouped_id, int) and not isinstance(raw_grouped_id, bool)
            else None
        )
        text = _extract_message_text(message)
        timestamp = _extract_timestamp(message)
        channel_title = self._active_channels[chat_id]

        is_downloadable_image, has_media, media_type, suffix = classify_message_media(
            message
        )

        image_path: str | None = None
        if is_downloadable_image:
            image_path = await self._download_image(event, chat_id, message_id, suffix)

        item = IncomingMessageItem(
            chat_id=chat_id,
            channel_title=channel_title,
            message_id=message_id,
            grouped_id=grouped_id,
            text=text,
            image_path=image_path,
            has_media=has_media or bool(image_path),
            media_type=media_type,
            timestamp=timestamp,
        )
        await self.batcher.add_message(item)

    async def _download_image(
        self,
        event: Any,
        chat_id: int,
        message_id: int,
        suffix: str,
    ) -> str | None:
        """Download a photo or image document into `settings.tmp_media_dir`."""
        self.settings.tmp_media_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{chat_id}_{message_id}_{uuid.uuid4().hex[:8]}{suffix}"
        target_path = self.settings.tmp_media_dir / filename
        try:
            downloaded = await event.download_media(file=str(target_path))
        except Exception:
            logger.exception(
                "Failed to download image media chat_id=%s message_id=%s",
                chat_id,
                message_id,
            )
            return None

        if not downloaded:
            logger.warning(
                "Empty download result for image media chat_id=%s message_id=%s",
                chat_id,
                message_id,
            )
            return None
        return str(downloaded)

    async def start(self) -> None:
        """Connect read-only MTProto client and listen until stopped or disconnected."""
        self._stop_event.clear()
        self.settings.tmp_media_dir.mkdir(parents=True, exist_ok=True)

        if self.client is None:
            session_path = Path(self.settings.tg_session_name)
            session_path.parent.mkdir(parents=True, exist_ok=True)
            self.client = TelegramClient(
                self.settings.tg_session_name,
                self.settings.tg_api_id,
                self.settings.tg_api_hash,
            )

        await self.client.connect()
        if not await self.client.is_user_authorized():
            await self.stop()
            raise RuntimeError(
                "Telegram MTProto session is not authorized. "
                "Run `python scripts/connect_telegram.py` interactively to authenticate first."
            )

        active_ids = list(self._active_channels.keys())
        if not active_ids:
            logger.warning(
                "No enabled channels configured; ReadOnlyTelegramListener is idle."
            )
        elif not self._handler_registered:
            self.client.add_event_handler(
                self.handle_new_message,
                events.NewMessage(chats=active_ids),
            )
            self._handler_registered = True
            logger.info(
                "ReadOnlyTelegramListener registered on %d enabled channel(s).",
                len(active_ids),
            )

        stop_task = asyncio.create_task(self._stop_event.wait())
        disconnect_task = asyncio.create_task(self.client.run_until_disconnected())
        try:
            done, pending = await asyncio.wait(
                {stop_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            for task in done:
                task.result()
        finally:
            await self.stop()

    async def stop(self) -> None:
        """Signal shutdown, flush pending batches, and disconnect the MTProto client."""
        self._stop_event.set()
        await self.batcher.stop()
        if self.client is not None and self.client.is_connected():
            await self.client.disconnect()
