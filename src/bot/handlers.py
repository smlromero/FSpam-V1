"""Private Telegram bot command, callback, and AI chat handlers."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.middleware import OwnerOnlyMiddleware
from src.core.config import Settings
from src.core.schemas import (
    ChannelSpamStats,
    FeedbackLabel,
    MatchOverlap,
    StoredTicket,
    TicketStatus,
)

logger = logging.getLogger(__name__)

_TELEGRAM_CHUNK_LIMIT = 4000
_FEEDBACK_SNIPPET_LIMIT = 500


def split_text_chunks(text: str, max_len: int = _TELEGRAM_CHUNK_LIMIT) -> list[str]:
    """Split long text into chunks of at most `max_len` characters.

    Prefers splitting at newline boundaries, then spaces, falling back to a hard
    character boundary only when a single token exceeds `max_len`.
    """
    if max_len <= 0:
        raise ValueError("max_len must be a positive integer")
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break

        split_at = remaining.rfind("\n", 1, max_len + 1)
        if split_at != -1:
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at + 1 :]
            continue

        split_at = remaining.rfind(" ", 1, max_len + 1)
        if split_at != -1:
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at + 1 :]
            continue

        chunks.append(remaining[:max_len])
        remaining = remaining[max_len:]

    return chunks


async def _send_chunked(
    message: Message,
    text: str,
    *,
    parse_mode: str | None = None,
) -> None:
    for chunk in split_text_chunks(text, max_len=_TELEGRAM_CHUNK_LIMIT):
        await message.answer(
            chunk,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )


def _format_today_tickets(tickets: list[StoredTicket], today_str: str) -> str:
    lines = [f"<b>📅 Picks de hoy ({html.escape(today_str)}) — {len(tickets)} encontrado(s)</b>"]
    for ticket in tickets:
        kind = "🧩 Combinada" if ticket.es_combinada else "🎯 Simple"
        cuota = f"{ticket.cuota_total:.2f}" if ticket.cuota_total is not None else "N/D"
        lines.append("")
        lines.append(
            f"{kind} <b>#{ticket.id}</b> · {html.escape(ticket.channel_title)}"
            f" · Cuota: <b>{cuota}</b> · Estado: <b>{html.escape(ticket.status.value)}</b>"
        )
        lines.append(html.escape(ticket.resumen_corto))
    return "\n".join(lines)


def _format_overlaps(overlaps: list[MatchOverlap]) -> str:
    lines = [f"<b>🔁 Coincidencias entre canales ({len(overlaps)})</b>"]
    for overlap in overlaps:
        channel_list = ", ".join(html.escape(ch) for ch in overlap.channels)
        lines.append("")
        lines.append(
            f"<b>{html.escape(overlap.partido_display)}</b> "
            f"({overlap.channel_count} canales: {channel_list})"
        )
        for entry in overlap.tickets:
            channel = html.escape(str(entry.get("channel_title") or entry.get("channel") or "?"))
            mercado = html.escape(str(entry.get("mercado") or entry.get("resumen_corto") or "N/D"))
            cuota_raw = entry.get("cuota_seleccion")
            if cuota_raw is None:
                cuota_raw = entry.get("cuota_total")
            cuota_part = (
                f" @ {float(cuota_raw):.2f}"
                if isinstance(cuota_raw, (int, float))
                else ""
            )
            ticket_id = entry.get("ticket_id") or entry.get("id")
            id_part = f"#{ticket_id} " if ticket_id is not None else ""
            lines.append(f"  • {id_part}{channel}: {mercado}{cuota_part}")
    return "\n".join(lines)


def _format_channels(channels: list[dict[str, Any]]) -> str:
    lines = [f"<b>📡 Canales monitoreados ({len(channels)})</b>"]
    for ch in channels:
        status_icon = "🟢 Activo" if ch.get("enabled") else "⚪ Desactivado"
        title = html.escape(str(ch.get("title") or "Sin nombre"))
        chat_id = ch.get("telegram_chat_id", "N/D")
        lines.append(f"• {status_icon} — <b>{title}</b> (<code>{html.escape(str(chat_id))}</code>)")
    return "\n".join(lines)


def _format_spam_stats(stats: list[ChannelSpamStats]) -> str:
    lines = ["<b>📊 Estadísticas de señal vs spam por canal</b>"]
    for item in stats:
        status_icon = "🟢" if item.enabled else "⚪"
        spam_pct = item.spam_ratio * 100.0
        lines.append("")
        lines.append(f"{status_icon} <b>{html.escape(item.title)}</b> ({item.total_messages} msgs)")
        lines.append(
            f"   Picks: <b>{item.picks_count}</b> · "
            f"Resultados: <b>{item.results_count}</b> · "
            f"Spam: <b>{item.spam_count}</b> ({spam_pct:.1f}%)"
        )
    return "\n".join(lines)


def _extract_existing_rows(message: Any) -> list[list[InlineKeyboardButton]]:
    markup = getattr(message, "reply_markup", None)
    keyboard = getattr(markup, "inline_keyboard", None)
    if not keyboard or not isinstance(keyboard, list):
        return []
    return [list(row) for row in keyboard]


async def _safe_edit_reply_markup(
    message: Any,
    reply_markup: InlineKeyboardMarkup,
) -> None:
    edit_fn = getattr(message, "edit_reply_markup", None)
    if message is None or not callable(edit_fn):
        return
    try:
        await edit_fn(reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        logger.debug("Skipping reply markup update: %s", exc)
    except Exception:
        logger.warning("Unexpected error updating inline keyboard markup", exc_info=True)


def _extract_message_snippet(message: Any) -> str | None:
    raw = getattr(message, "text", None) or getattr(message, "caption", None)
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    return cleaned[:_FEEDBACK_SNIPPET_LIMIT]


def create_bot_router(
    repository: Any,
    agent: Any,
    timezone_name: str = "America/Lima",
) -> Router:
    """Create the aiogram Router containing all owner bot commands and callbacks."""
    router = Router(name="owner_bot")
    tzinfo = ZoneInfo(timezone_name)

    @router.message(CommandStart())
    async def handle_start(message: Message) -> None:
        welcome = (
            "<b>🤖 Filtro Inteligente de Picks</b>\n\n"
            "Comandos disponibles:\n"
            "• /hoy — Ver picks registrados hoy\n"
            "• /coincidencias — Partidos recomendados en 2 o más canales\n"
            "• /canales — Listar canales monitoreados\n"
            "• /spam_stats — Métricas de señal vs spam por canal\n\n"
            "También puedes escribirme cualquier pregunta en texto libre y la responderá "
            "el agente IA usando tu historial de picks."
        )
        await message.answer(welcome, parse_mode="HTML", disable_web_page_preview=True)

    @router.message(Command("hoy"))
    async def handle_today(message: Message) -> None:
        today_str = datetime.now(tzinfo).date().isoformat()
        try:
            tickets = await repository.query_tickets(
                date_from=today_str,
                date_to=today_str,
                limit=20,
            )
        except Exception:
            logger.exception("Failed to load today's picks")
            await message.answer("No se pudieron consultar los picks de hoy. Intenta nuevamente.")
            return

        if not tickets:
            await message.answer(
                f"No hay picks registrados para hoy ({html.escape(today_str)}).",
                parse_mode="HTML",
            )
            return

        await _send_chunked(message, _format_today_tickets(tickets, today_str), parse_mode="HTML")

    @router.message(Command("coincidencias"))
    async def handle_overlaps(message: Message) -> None:
        try:
            overlaps = await repository.find_match_overlaps(date_from=None, min_channels=2)
        except Exception:
            logger.exception("Failed to load match overlaps")
            await message.answer("No se pudieron consultar las coincidencias. Intenta nuevamente.")
            return

        if not overlaps:
            await message.answer("No se encontraron partidos con picks en 2 o más canales.")
            return

        await _send_chunked(message, _format_overlaps(overlaps), parse_mode="HTML")

    @router.message(Command("canales"))
    async def handle_channels(message: Message) -> None:
        try:
            channels = await repository.list_channels()
        except Exception:
            logger.exception("Failed to list channels")
            await message.answer("No se pudo obtener la lista de canales. Intenta nuevamente.")
            return

        if not channels:
            await message.answer("No hay canales monitoreados registrados todavía.")
            return

        await _send_chunked(message, _format_channels(channels), parse_mode="HTML")

    @router.message(Command("spam_stats"))
    async def handle_spam_stats(message: Message) -> None:
        try:
            stats = await repository.get_channel_spam_stats()
        except Exception:
            logger.exception("Failed to load channel spam stats")
            await message.answer("No se pudieron obtener las estadísticas de spam.")
            return

        if not stats:
            await message.answer("Aún no hay estadísticas registradas por canal.")
            return

        await _send_chunked(message, _format_spam_stats(stats), parse_mode="HTML")

    @router.callback_query(F.data == "noop")
    async def handle_noop(callback: CallbackQuery) -> None:
        await callback.answer()

    @router.callback_query(F.data.startswith("fb:"))
    async def handle_feedback(callback: CallbackQuery) -> None:
        data = callback.data or ""
        parts = data.split(":")
        if len(parts) != 4 or parts[1] not in {"util", "spam"}:
            await callback.answer("Acción de feedback no válida.", show_alert=True)
            return

        action = parts[1]
        try:
            raw_message_id = int(parts[2])
            ticket_id = int(parts[3])
        except ValueError:
            await callback.answer("Identificadores no válidos.", show_alert=True)
            return

        label = FeedbackLabel.UTIL if action == "util" else FeedbackLabel.SPAM
        snippet = _extract_message_snippet(callback.message)

        try:
            await repository.record_feedback(raw_message_id, label, snippet=snippet)
        except Exception:
            logger.exception("Failed to record feedback for raw_message_id=%s", raw_message_id)
            await callback.answer("Error al guardar tu feedback.", show_alert=True)
            return

        toast = "✅ Guardado como Útil" if label == FeedbackLabel.UTIL else "🗑️ Guardado como Spam"
        await callback.answer(toast)

        badge = "✅ Feedback: Útil" if label == FeedbackLabel.UTIL else "🗑️ Feedback: Spam"
        existing_rows = _extract_existing_rows(callback.message)
        status_row = (
            existing_rows[1]
            if len(existing_rows) >= 2
            else [
                InlineKeyboardButton(
                    text="💰 Marcar Apostado",
                    callback_data=f"st:apostado:{ticket_id}",
                )
            ]
        )
        new_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=badge, callback_data="noop")],
                status_row,
            ]
        )
        await _safe_edit_reply_markup(callback.message, new_markup)

    @router.callback_query(F.data.startswith("st:apostado:"))
    async def handle_mark_apostado(callback: CallbackQuery) -> None:
        data = callback.data or ""
        parts = data.split(":")
        if len(parts) != 3:
            await callback.answer("Acción de estado no válida.", show_alert=True)
            return

        try:
            ticket_id = int(parts[2])
        except ValueError:
            await callback.answer("ID de pick no válido.", show_alert=True)
            return

        try:
            updated = await repository.update_ticket_status(ticket_id, TicketStatus.APOSTADO)
        except Exception:
            logger.exception("Failed to update status for ticket_id=%s", ticket_id)
            await callback.answer("Error al actualizar el estado del pick.", show_alert=True)
            return

        if updated is None:
            await callback.answer(f"No se encontró el pick #{ticket_id}.", show_alert=True)
            return

        await callback.answer(f"💰 Pick #{ticket_id} marcado como APOSTADO")

        existing_rows = _extract_existing_rows(callback.message)
        if existing_rows:
            first_row = existing_rows[0]
            new_markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    first_row,
                    [InlineKeyboardButton(text="💰 Estado: Apostado", callback_data="noop")],
                ]
            )
            await _safe_edit_reply_markup(callback.message, new_markup)

    @router.message(F.text & ~F.text.startswith("/"))
    async def handle_free_text(message: Message) -> None:
        user_text = (message.text or "").strip()
        if not user_text:
            return

        try:
            reply = await agent.chat(user_text)
        except Exception as exc:  # noqa: BLE001
            logger.error("Agent chat failed with %s", type(exc).__name__)
            await message.answer(
                "Ocurrió un error al consultar al agente IA. "
                "Intenta nuevamente en unos momentos."
            )
            return

        safe_reply = (reply or "").strip() or "No obtuve una respuesta del agente IA."
        await _send_chunked(message, safe_reply, parse_mode=None)

    return router


def create_dispatcher(
    settings: Settings,
    repository: Any,
    agent: Any,
) -> Dispatcher:
    """Create and configure the aiogram Dispatcher with owner-only security."""
    dp = Dispatcher()
    owner_middleware = OwnerOnlyMiddleware(settings.owner_telegram_id)
    dp.message.outer_middleware(owner_middleware)
    dp.callback_query.outer_middleware(owner_middleware)
    dp.include_router(
        create_bot_router(repository, agent, timezone_name=settings.timezone)
    )
    return dp
