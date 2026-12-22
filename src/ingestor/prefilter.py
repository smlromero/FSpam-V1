"""Deterministic pre-filter to drop empty, noisy, or obvious spam bundles."""

from __future__ import annotations

import re
import unicodedata

from pydantic import BaseModel

from src.core.schemas import IncomingBundle

_INVITE_LINK_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"t\.me/\+|"
    r"t\.me/joinchat/|"
    r"telegram\.me/joinchat/|"
    r"chat\.whatsapp\.com|"
    r"wa\.me/"
    r")",
    re.IGNORECASE,
)

_PROMO_PATTERNS: tuple[str, ...] = (
    "stake 10 garantizado",
    "cupos limitados",
    "ultimos cupos",
    "grupo vip",
    "grupos vip",
    "canal vip",
    "canales vip",
    "escribeme al privado",
    "bono de bienvenida",
    "codigo promocional",
    "ganancias garantizadas",
    "100% seguro",
    "acceso vip",
    "suscribete al vip",
    "inversion segura",
    "pide info al dm",
)

_MATCH_INDICATOR_RE = re.compile(r"(?:\bvs\.?\b|\s[-–—]\s)", re.IGNORECASE)
_ODDS_INDICATOR_RE = re.compile(
    r"(?:(?<![a-z0-9_])@\d+(?:[.,]\d+)?\b|\bcuota\s*:?\s*\d+(?:[.,]\d+)?\b)",
    re.IGNORECASE,
)


class PrefilterResult(BaseModel):
    """Decision returned by the deterministic pre-filter stage."""

    should_process: bool
    reason: str


def _normalize_text(text: str) -> str:
    """Lowercase, strip combining accents, and collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", text)
    without_accents = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", without_accents.lower()).strip()


def _has_concrete_bet_signal(normalized_text: str) -> bool:
    """Return True when text contains both a match separator and odds indicator."""
    return bool(
        _MATCH_INDICATOR_RE.search(normalized_text)
        and _ODDS_INDICATOR_RE.search(normalized_text)
    )


def prefilter_bundle(bundle: IncomingBundle) -> PrefilterResult:
    """Apply fast deterministic rules before invoking the multimodal LLM."""
    if bundle.has_images:
        return PrefilterResult(should_process=True, reason="contains_image")

    stripped = bundle.text.strip()
    if not stripped:
        return PrefilterResult(should_process=False, reason="empty_or_non_image_media")

    alnum_count = sum(1 for ch in stripped if ch.isalnum())
    if alnum_count < 4:
        return PrefilterResult(should_process=False, reason="noise_or_too_short")

    if _INVITE_LINK_RE.search(stripped):
        return PrefilterResult(should_process=False, reason="obvious_invite_spam")

    normalized = _normalize_text(stripped)
    if any(pattern in normalized for pattern in _PROMO_PATTERNS) and not _has_concrete_bet_signal(
        normalized
    ):
        return PrefilterResult(should_process=False, reason="obvious_promo_spam")

    return PrefilterResult(should_process=True, reason="passed_prefilter")
