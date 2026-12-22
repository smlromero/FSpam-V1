"""HTML ticket formatting, inline keyboards, and proactive Telegram alerts."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.core.schemas import ExtractedTicket, StoredTicket

logger = logging.getLogger(__name__)

_EXPIRED_WARNING_HTML = (
    "⚠️ <b>ATENCIÓN:</b> Uno o más eventos de este pick ya podrían haber iniciado o finalizado."
)


def build_ticket_keyboard(raw_message_id: int, ticket_id: int) -> InlineKeyboardMarkup:
    """Build inline feedback and status-update buttons for a pick alert."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Útil",
                    callback_data=f"fb:util:{raw_message_id}:{ticket_id}",
                ),
                InlineKeyboardButton(
                    text="🗑️ Spam",
                    callback_data=f"fb:spam:{raw_message_id}:{ticket_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💰 Marcar Apostado",
                    callback_data=f"st:apostado:{ticket_id}",
                ),
            ],
        ]
    )


def is_selection_expired(hora_evento_iso: str | None, now: datetime) -> bool:
    """Return True if an ISO event timestamp is earlier than `now`.

    Normalizes a trailing ``"Z"``/``"z"`` to ``"+00:00"``. Naive timestamps
    inherit ``now.tzinfo``. Empty or unparseable values safely return ``False``.
    """
    if not hora_evento_iso or not isinstance(hora_evento_iso, str):
        return False

    normalized = hora_evento_iso.strip()
    if not normalized:
        return False
    if normalized.endswith(("Z", "z")):
        normalized = f"{normalized[:-1]}+00:00"

    try:
        event_dt = datetime.fromisoformat(normalized)
    except ValueError:
        return False

    if event_dt.tzinfo is None:
        event_dt = event_dt.replace(tzinfo=now.tzinfo)
    if now.tzinfo is None and event_dt.tzinfo is not None:
        return event_dt < now.replace(tzinfo=event_dt.tzinfo)
    return event_dt < now


def format_ticket_html(
    ticket: StoredTicket | ExtractedTicket,
    *,
    channel_title: str | None = None,
    ticket_id: int | None = None,
    now: datetime | None = None,
    timezone_name: str = "America/Lima",
) -> str:
    """Format a stored or extracted ticket into safe Telegram HTML."""
    is_stored = isinstance(ticket, StoredTicket)
    reference_now = now if now is not None else datetime.now(ZoneInfo(timezone_name))

    badge = "🧩 COMBINADA / PARLAY" if ticket.es_combinada else "🎯 PICK SIMPLE"
    resolved_ticket_id = ticket_id if ticket_id is not None else (ticket.id if is_stored else None)
    resolved_channel = (
        channel_title
        if channel_title is not None
        else (ticket.channel_title if is_stored else None)
    )

    header = f"<b>{badge}</b>"
    if resolved_ticket_id is not None:
        header = f"{header} <b>#{resolved_ticket_id}</b>"

    lines: list[str] = [header]

    if resolved_channel:
        lines.append(f"<b>Canal:</b> {html.escape(resolved_channel)}")

    cuota_text = f"{ticket.cuota_total:.2f}" if ticket.cuota_total is not None else "N/D"
    lines.append(f"<b>Cuota total:</b> {cuota_text}")

    if ticket.stake:
        lines.append(f"<b>Stake:</b> {html.escape(ticket.stake)}")
    if ticket.casa_apuestas:
        lines.append(f"<b>Casa:</b> {html.escape(ticket.casa_apuestas)}")

    if is_stored:
        lines.append(f"<b>Estado:</b> {html.escape(ticket.status.value)}")
        if ticket.monto_apostado is not None:
            lines.append(f"<b>Monto apostado:</b> {ticket.monto_apostado:.2f}")

    has_expired = False
    if ticket.selecciones:
        lines.append("")
        lines.append("<b>Selecciones:</b>")
        for idx, sel in enumerate(ticket.selecciones, start=1):
            if is_selection_expired(sel.hora_evento_iso, reference_now):
                has_expired = True

            deporte = html.escape(sel.deporte)
            if sel.liga:
                category_tag = f"{deporte} | {html.escape(sel.liga)}"
            else:
                category_tag = deporte

            lines.append(f"{idx}. <b>[{category_tag}]</b> {html.escape(sel.partido)}")
            lines.append(f"   • Mercado: {html.escape(sel.mercado)}")
            if sel.cuota_seleccion is not None:
                lines.append(f"   • Cuota: {sel.cuota_seleccion:.2f}")
            if sel.hora_evento_iso:
                lines.append(f"   • Hora: {html.escape(sel.hora_evento_iso)}")

    lines.append("")
    lines.append(f"<b>Resumen:</b> {html.escape(ticket.resumen_corto)}")

    if has_expired:
        lines.append("")
        lines.append(_EXPIRED_WARNING_HTML)

    return "\n".join(lines)


class TelegramNotifier:
    """Sends proactive HTML pick alerts with inline action buttons to the owner."""

    def __init__(
        self,
        bot: Bot,
        owner_telegram_id: int,
        timezone_name: str = "America/Lima",
    ) -> None:
        self.bot = bot
        self.owner_telegram_id = owner_telegram_id
        self.timezone_name = timezone_name

    async def notify_pick(self, ticket: StoredTicket) -> Any:
        """Format and deliver a persisted pick notification to the owner chat."""
        text = format_ticket_html(ticket, timezone_name=self.timezone_name)
        keyboard = build_ticket_keyboard(ticket.raw_message_id, ticket.id)
        logger.info("Sending pick alert ticket_id=%s to owner", ticket.id)
        return await self.bot.send_message(
            chat_id=self.owner_telegram_id,
            text=text,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
