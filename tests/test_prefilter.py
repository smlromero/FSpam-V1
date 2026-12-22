"""Tests for the deterministic zero-cost prefilter."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.core.schemas import IncomingBundle
from src.ingestor.prefilter import prefilter_bundle


def _bundle(
    *,
    text: str = "",
    image_paths: list[str] | None = None,
    has_media: bool = False,
    media_types: list[str] | None = None,
) -> IncomingBundle:
    return IncomingBundle(
        chat_id=-100123456,
        channel_title="Canal Test",
        message_ids=[1],
        text=text,
        image_paths=image_paths or [],
        has_media=has_media,
        media_types=media_types or [],
        timestamp=datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("bundle_kwargs", "expected_reason"),
    [
        ({"text": "", "has_media": True, "media_types": ["sticker"]}, "empty_or_non_image_media"),
        ({"text": "   ", "has_media": True, "media_types": ["voice"]}, "empty_or_non_image_media"),
        ({"text": ""}, "empty_or_non_image_media"),
        ({"text": "🔥🔥🔥✅"}, "noise_or_too_short"),
        ({"text": "ok"}, "noise_or_too_short"),
        ({"text": "Únete aquí ahora https://t.me/+AbCdEfGh123"}, "obvious_invite_spam"),
        ({"text": "Grupo gratis en https://chat.whatsapp.com/XYZ987"}, "obvious_invite_spam"),
        (
            {"text": "Stake 10 garantizado!! Últimos cupos para el grupo VIP, escríbeme al privado"},
            "obvious_promo_spam",
        ),
        (
            {"text": "Bono de bienvenida 100% seguro, usa mi código promocional hoy"},
            "obvious_promo_spam",
        ),
    ],
)
def test_prefilter_rejects_obvious_noise_and_spam(
    bundle_kwargs: dict,
    expected_reason: str,
) -> None:
    """Noise, non-image empty media, invite links, and VIP text spam are dropped at $0 cost."""
    result = prefilter_bundle(_bundle(**bundle_kwargs))
    assert result.should_process is False
    assert result.reason == expected_reason


def test_prefilter_always_allows_messages_with_image() -> None:
    """Any bundle with an attached image must pass through to multimodal Gemini."""
    empty_caption = prefilter_bundle(
        _bundle(
            text="",
            image_paths=["/tmp/betslip.jpg"],
            has_media=True,
            media_types=["photo"],
        )
    )
    assert empty_caption.should_process is True
    assert empty_caption.reason == "contains_image"

    promo_caption = prefilter_bundle(
        _bundle(
            text="Grupo VIP t.me/+invite123",
            image_paths=["/tmp/screenshot.png"],
            has_media=True,
            media_types=["photo"],
        )
    )
    assert promo_caption.should_process is True
    assert promo_caption.reason == "contains_image"


def test_prefilter_allows_legitimate_text_pick() -> None:
    """A genuine textual sports pick should pass prefiltering."""
    result = prefilter_bundle(
        _bundle(text="Real Madrid vs Barcelona — Ambos anotan @1.75 Stake 2% Betano")
    )
    assert result.should_process is True
    assert result.reason == "passed_prefilter"
