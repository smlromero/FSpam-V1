"""Security middleware restricting bot interaction to the configured owner."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

logger = logging.getLogger(__name__)


class OwnerOnlyMiddleware(BaseMiddleware):
    """Drop all Telegram updates whose sender is not `owner_telegram_id`."""

    def __init__(self, owner_telegram_id: int) -> None:
        self.owner_telegram_id = owner_telegram_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from_user = getattr(event, "from_user", None)
        user_id = getattr(from_user, "id", None)
        if from_user is None or user_id != self.owner_telegram_id:
            logger.debug(
                "Ignored unauthorized %s event from user_id=%s",
                type(event).__name__,
                user_id,
            )
            return None
        return await handler(event, data)
