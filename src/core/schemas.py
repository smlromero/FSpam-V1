"""Immutable shared Pydantic v2 schemas and DTOs across all layers."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class MessageCategory(str, Enum):
    """High-level classification assigned to each incoming message bundle."""

    PICK_ACTIVO = "PICK_ACTIVO"
    RESULTADO_SEGUIMIENTO = "RESULTADO_SEGUIMIENTO"
    SPAM_PROMO = "SPAM_PROMO"


class TicketStatus(str, Enum):
    """Lifecycle status of an actionable betting ticket."""

    PENDIENTE = "PENDIENTE"
    APOSTADO = "APOSTADO"
    IGNORADO = "IGNORADO"
    GANADO = "GANADO"
    PERDIDO = "PERDIDO"


class FeedbackLabel(str, Enum):
    """User feedback label recorded from Telegram inline buttons."""

    UTIL = "UTIL"
    SPAM = "SPAM"


class BetSelection(BaseModel):
    """Individual betting leg inside a simple or combined ticket."""

    deporte: str
    liga: str | None = None
    partido: str
    mercado: str
    cuota_seleccion: float | None = None
    hora_evento_iso: str | None = None


class ExtractedTicket(BaseModel):
    """Structured output returned by the multimodal Gemini classifier."""

    categoria: MessageCategory
    confianza: float = Field(..., ge=0.0, le=1.0)
    es_combinada: bool = False
    cuota_total: float | None = None
    stake: str | None = None
    casa_apuestas: str | None = None
    resumen_corto: str
    razon_clasificacion: str
    selecciones: list[BetSelection] = Field(default_factory=list)

    @model_validator(mode="after")
    def enforce_combinada_flag(self) -> ExtractedTicket:
        """Automatically mark tickets with 2 or more selections as combined."""
        if len(self.selecciones) >= 2:
            self.es_combinada = True
        return self


class IncomingBundle(BaseModel):
    """Grouped text, image paths, and metadata from a channel message burst."""

    chat_id: int
    channel_title: str
    message_ids: list[int] = Field(default_factory=list)
    grouped_id: int | None = None
    text: str = ""
    image_paths: list[str] = Field(default_factory=list)
    has_media: bool = False
    media_types: list[str] = Field(default_factory=list)
    timestamp: datetime

    @property
    def primary_message_id(self) -> int:
        """Return the first message ID in the bundle, or 0 if empty."""
        return self.message_ids[0] if self.message_ids else 0

    @property
    def has_images(self) -> bool:
        """Return True if at least one downloaded image path is attached."""
        return len(self.image_paths) > 0


class FeedbackExample(BaseModel):
    """Historical user feedback row used as few-shot calibration context."""

    id: int
    raw_message_id: int
    original_category: str
    user_label: FeedbackLabel
    snippet: str
    created_at: str


class StoredSelection(BaseModel):
    """Persisted selection row belonging to a stored ticket."""

    id: int
    ticket_id: int
    deporte: str
    liga: str | None = None
    partido: str
    mercado: str
    cuota_seleccion: float | None = None
    hora_evento_iso: str | None = None


class StoredTicket(BaseModel):
    """Persisted betting ticket enriched with channel info and selections."""

    id: int
    raw_message_id: int
    channel_id: int
    channel_title: str
    telegram_chat_id: int
    es_combinada: bool
    cuota_total: float | None = None
    stake: str | None = None
    casa_apuestas: str | None = None
    resumen_corto: str
    status: TicketStatus
    monto_apostado: float | None = None
    published_at: str
    selecciones: list[StoredSelection] = Field(default_factory=list)


class SavedBundleResult(BaseModel):
    """Outcome of persisting a classified bundle in SQLite."""

    raw_message_id: int
    channel_id: int
    ticket_id: int | None = None
    category: MessageCategory
    duplicate: bool = False


class ChannelSpamStats(BaseModel):
    """Aggregated signal-vs-spam metrics for a monitored channel."""

    channel_id: int
    telegram_chat_id: int
    title: str
    enabled: bool
    total_messages: int
    picks_count: int
    results_count: int
    spam_count: int
    spam_ratio: float


class MatchOverlap(BaseModel):
    """Cross-channel overlap summary for a normalized match key."""

    normalized_partido: str
    partido_display: str
    channel_count: int
    channels: list[str]
    tickets: list[dict[str, Any]]
