"""Multimodal Gemini classifier with structured output and retry backoff."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import random
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from google import genai
from google.genai import errors, types

from src.ai.prompts import build_classifier_system_prompt
from src.core.config import Settings
from src.core.schemas import ExtractedTicket, FeedbackExample, IncomingBundle

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_EXTENSION_MIME_FALLBACKS = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _guess_mime_type(path: Path) -> str:
    """Guess image MIME type from file path, defaulting to `image/jpeg`."""
    suffix = path.suffix.lower()
    if suffix in _EXTENSION_MIME_FALLBACKS:
        return _EXTENSION_MIME_FALLBACKS[suffix]

    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


def _is_retryable_error(exc: Exception) -> bool:
    """Return True for transient network errors or retryable Gemini HTTP statuses."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, OSError) and not isinstance(
        exc, (FileNotFoundError, PermissionError, IsADirectoryError)
    ):
        return True

    if isinstance(exc, errors.APIError):
        return getattr(exc, "code", None) in _RETRYABLE_STATUS_CODES

    status_code = getattr(exc, "code", None)
    if status_code is None:
        status_code = getattr(exc, "status_code", None)
    return (
        isinstance(status_code, int)
        and not isinstance(status_code, bool)
        and status_code in _RETRYABLE_STATUS_CODES
    )


def _format_local_timestamp(timestamp: datetime, timezone_name: str) -> str:
    """Format bundle timestamp in the configured local timezone."""
    tz = ZoneInfo(timezone_name)
    if timestamp.tzinfo is None:
        local_ts = timestamp.replace(tzinfo=tz)
    else:
        local_ts = timestamp.astimezone(tz)
    return local_ts.isoformat(timespec="seconds")


class PickClassifier:
    """Classify Telegram betting bundles into structured `ExtractedTicket` models."""

    def __init__(
        self,
        settings: Settings,
        client: Any | None = None,
        *,
        max_retries: int = 3,
        base_backoff_seconds: float = 1.0,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if base_backoff_seconds < 0.0:
            raise ValueError("base_backoff_seconds must be >= 0.0")

        self.settings = settings
        self._client = client
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds

    @property
    def client(self) -> Any:
        """Lazily initialize the modern `google.genai.Client` when not injected."""
        if self._client is None:
            self._client = genai.Client(api_key=self.settings.gemini_api_key)
        return self._client

    def _build_contents(self, bundle: IncomingBundle) -> list[Any]:
        """Build multimodal Gemini contents list with metadata, text, and image parts."""
        local_ts = _format_local_timestamp(bundle.timestamp, self.settings.timezone)
        text_body = bundle.text.strip() or "(sin texto)"
        image_parts: list[types.Part] = []

        for raw_path in bundle.image_paths:
            path = Path(raw_path)
            if not path.is_file():
                logger.warning("Skipping missing image file during classification: %s", path)
                continue
            image_parts.append(
                types.Part.from_bytes(
                    data=path.read_bytes(),
                    mime_type=_guess_mime_type(path),
                )
            )

        context_text = (
            f"Canal: {bundle.channel_title}\n"
            f"Chat ID: {bundle.chat_id}\n"
            f"Message IDs: {bundle.message_ids}\n"
            f"Fecha y hora del mensaje ({self.settings.timezone}): {local_ts}\n"
            f"Imágenes adjuntas: {len(image_parts)}\n"
            f"Texto del mensaje:\n{text_body}"
        )

        contents: list[Any] = [types.Part.from_text(text=context_text)]
        contents.extend(image_parts)
        return contents

    @staticmethod
    def _parse_response(response: Any) -> ExtractedTicket:
        """Parse `ExtractedTicket` from `response.parsed` or JSON fallback `response.text`."""
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, ExtractedTicket):
            return parsed
        if isinstance(parsed, dict):
            return ExtractedTicket.model_validate(parsed)

        raw_text = getattr(response, "text", None)
        if not raw_text:
            raise ValueError("La respuesta de Gemini está vacía y no contiene JSON válido.")
        return ExtractedTicket.model_validate_json(raw_text)

    async def classify(
        self,
        bundle: IncomingBundle,
        feedback_examples: list[FeedbackExample] | None = None,
    ) -> ExtractedTicket:
        """Classify an incoming bundle using Gemini multimodal structured output."""
        system_prompt = build_classifier_system_prompt(
            timezone_name=self.settings.timezone,
            now=bundle.timestamp,
            feedback_examples=feedback_examples,
        )
        contents = self._build_contents(bundle)
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_schema=ExtractedTicket,
            temperature=0.1,
        )

        total_attempts = self.max_retries + 1
        last_exc: Exception | None = None

        for attempt in range(total_attempts):
            try:
                response = await self.client.aio.models.generate_content(
                    model=self.settings.gemini_model,
                    contents=contents,
                    config=config,
                )
                return self._parse_response(response)
            except Exception as exc:
                last_exc = exc
                is_last_attempt = attempt >= self.max_retries
                if is_last_attempt or not _is_retryable_error(exc):
                    raise

                delay = self.base_backoff_seconds * (2**attempt) + random.uniform(0.0, 0.25)
                logger.warning(
                    "Retryable error classifying bundle (attempt %d/%d, chat=%s): %s; "
                    "retrying in %.2fs",
                    attempt + 1,
                    total_attempts,
                    bundle.chat_id,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)

        raise RuntimeError("Classification retry loop exited unexpectedly.") from last_exc
