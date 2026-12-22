"""End-to-end mocked pipeline tests (Telethon -> Batcher -> Prefilter -> Gemini -> SQLite -> Bot)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram.types import Message

from src.ai.classifier import PickClassifier
from src.ai.prompts import build_classifier_system_prompt
from src.bot.middleware import OwnerOnlyMiddleware
from src.bot.notifier import TelegramNotifier, format_ticket_html
from src.core.config import ChannelConfig, Settings
from src.core.schemas import (
    BetSelection,
    ExtractedTicket,
    FeedbackLabel,
    IncomingBundle,
    MessageCategory,
)
from src.db.database import Database
from src.db.repository import PicksRepository
from src.ingestor.batcher import MessageBatcher
from src.ingestor.listener import ReadOnlyTelegramListener
from src.main import process_bundle


def _fake_gemini_client(extracted: ExtractedTicket) -> SimpleNamespace:
    """Build a minimal async mock matching `google.genai.Client.aio.models.generate_content`."""
    response = SimpleNamespace(parsed=extracted, text=extracted.model_dump_json())
    generate_content = AsyncMock(return_value=response)
    return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))


def _fake_bot() -> SimpleNamespace:
    return SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=777)))


def _fake_telethon_event(
    *,
    chat_id: int,
    msg_id: int,
    text: str,
    date: datetime,
    has_photo: bool = False,
    source_image: Path | None = None,
) -> SimpleNamespace:
    msg = SimpleNamespace(
        id=msg_id,
        grouped_id=None,
        raw_text=text,
        message=text,
        text=text,
        date=date,
        photo=object() if has_photo else None,
        sticker=None,
        voice=None,
        audio=None,
        video=None,
        document=None,
        media=object() if has_photo else None,
    )

    async def _download_media(file: str | Path) -> str | None:
        if not has_photo or source_image is None:
            return None
        dest = Path(file)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source_image.read_bytes())
        return str(dest)

    return SimpleNamespace(chat_id=chat_id, message=msg, download_media=_download_media)


async def _count_rows(db: Database, table: str) -> int:
    async with db.connection.execute(f"SELECT COUNT(*) AS cnt FROM {table}") as cur:
        row = await cur.fetchone()
    return int(row["cnt"])


async def test_pipeline_four_scenarios_with_mocks(
    dummy_settings: Settings,
    db: Database,
    repository: PicksRepository,
    make_sample_image,
) -> None:
    """Verify simple pick, 3-leg parlay, past result, and VIP spam end-to-end."""
    sample_img = make_sample_image("source.jpg")
    channels = [ChannelConfig(telegram_chat_id=-100555, title="Tipster Elite", enabled=True)]
    await repository.sync_channels(channels)

    queue: asyncio.Queue[IncomingBundle] = asyncio.Queue()
    batcher = MessageBatcher(queue, window_seconds=0.0)
    listener = ReadOnlyTelegramListener(dummy_settings, batcher, channels, client=object())
    now_iso = (datetime.now(UTC) + timedelta(hours=4)).isoformat()

    # 1) Simple active pick (photo + caption via mocked Telethon event)
    simple_ticket = ExtractedTicket(
        categoria=MessageCategory.PICK_ACTIVO,
        confianza=0.95,
        es_combinada=False,
        cuota_total=1.92,
        stake="2%",
        casa_apuestas="Betano",
        resumen_corto="Real Madrid gana al descanso",
        razon_clasificacion="Recomendación activa pre-partido con cuota y stake.",
        selecciones=[
            BetSelection(
                deporte="Fútbol",
                liga="LaLiga",
                partido="Real Madrid vs Sevilla",
                mercado="Gana local al descanso",
                cuota_seleccion=1.92,
                hora_evento_iso=now_iso,
            )
        ],
    )
    bot1 = _fake_bot()
    notifier1 = TelegramNotifier(bot1, dummy_settings.owner_telegram_id, dummy_settings.timezone)
    gemini1 = _fake_gemini_client(simple_ticket)
    classifier1 = PickClassifier(dummy_settings, client=gemini1, max_retries=0)

    await listener.handle_new_message(
        _fake_telethon_event(
            chat_id=-100555,
            msg_id=10,
            text="Pick del día Stake 2%",
            date=datetime.now(UTC),
            has_photo=True,
            source_image=sample_img,
        )
    )
    bundle1 = await queue.get()
    downloaded_path1 = Path(bundle1.image_paths[0])
    assert downloaded_path1.exists()

    saved1 = await process_bundle(
        bundle1,
        repository=repository,
        classifier=classifier1,
        notifier=notifier1,
    )
    assert saved1 is not None
    assert saved1.category == MessageCategory.PICK_ACTIVO
    assert saved1.ticket_id is not None
    assert not downloaded_path1.exists(), "Temp media must be cleaned up after processing"
    assert await _count_rows(db, "raw_messages") == 1
    assert await _count_rows(db, "tickets") == 1
    assert await _count_rows(db, "selections") == 1
    bot1.send_message.assert_awaited_once()
    sent_kwargs = bot1.send_message.await_args.kwargs
    assert sent_kwargs["chat_id"] == dummy_settings.owner_telegram_id
    assert sent_kwargs["parse_mode"] == "HTML"
    assert "Real Madrid vs Sevilla" in sent_kwargs["text"]
    button_texts = [
        btn.text
        for row in sent_kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert button_texts == ["✅ Útil", "🗑️ Spam", "💰 Marcar Apostado"]

    # 2) Combined parlay (3 selections -> 1 ticket row + 3 selection rows)
    parlay_ticket = ExtractedTicket(
        categoria=MessageCategory.PICK_ACTIVO,
        confianza=0.92,
        es_combinada=False,  # model_validator should auto-promote to True!
        cuota_total=4.35,
        stake="1%",
        casa_apuestas="Bet365",
        resumen_corto="Combinada europea de 3 selecciones",
        razon_clasificacion="Parlay activo con 3 partidos próximos.",
        selecciones=[
            BetSelection(
                deporte="Fútbol",
                liga="Champions League",
                partido="Arsenal vs Inter",
                mercado="Más de 1.5 goles",
                cuota_seleccion=1.35,
                hora_evento_iso=now_iso,
            ),
            BetSelection(
                deporte="Fútbol",
                liga="Champions League",
                partido="PSG vs Atlético",
                mercado="Ambos anotan",
                cuota_seleccion=1.78,
                hora_evento_iso=now_iso,
            ),
            BetSelection(
                deporte="Tenis",
                liga="ATP",
                partido="Alcaraz vs Sinner",
                mercado="Más de 21.5 juegos",
                cuota_seleccion=1.81,
                hora_evento_iso=now_iso,
            ),
        ],
    )
    bot2 = _fake_bot()
    notifier2 = TelegramNotifier(bot2, dummy_settings.owner_telegram_id, dummy_settings.timezone)
    classifier2 = PickClassifier(
        dummy_settings,
        client=_fake_gemini_client(parlay_ticket),
        max_retries=0,
    )
    bundle2 = IncomingBundle(
        chat_id=-100555,
        channel_title="Tipster Elite",
        message_ids=[20],
        text="Combinada x4.35 Stake 1%",
        timestamp=datetime.now(UTC),
    )
    saved2 = await process_bundle(
        bundle2,
        repository=repository,
        classifier=classifier2,
        notifier=notifier2,
    )
    assert saved2 is not None and saved2.ticket_id is not None
    stored2 = await repository.get_ticket_by_id(saved2.ticket_id)
    assert stored2 is not None and stored2.es_combinada is True
    assert len(stored2.selecciones) == 3
    assert await _count_rows(db, "tickets") == 2
    assert await _count_rows(db, "selections") == 4
    bot2.send_message.assert_awaited_once()
    assert "COMBINADA / PARLAY" in bot2.send_message.await_args.kwargs["text"]
    assert "Alcaraz vs Sinner" in bot2.send_message.await_args.kwargs["text"]

    # 3) Past result screenshot ("GREEN ✅") -> stored as RESULTADO_SEGUIMIENTO, NO alert
    result_img = make_sample_image("green.jpg", color=(0, 200, 0))
    result_classification = ExtractedTicket(
        categoria=MessageCategory.RESULTADO_SEGUIMIENTO,
        confianza=0.98,
        es_combinada=False,
        resumen_corto="Boleto cobrado GREEN de ayer",
        razon_clasificacion="Captura de apuesta ya ganada y pagada.",
        selecciones=[],
    )
    bot3 = _fake_bot()
    notifier3 = TelegramNotifier(bot3, dummy_settings.owner_telegram_id, dummy_settings.timezone)
    classifier3 = PickClassifier(
        dummy_settings,
        client=_fake_gemini_client(result_classification),
        max_retries=0,
    )
    bundle3 = IncomingBundle(
        chat_id=-100555,
        channel_title="Tipster Elite",
        message_ids=[30],
        text="GREEN ✅ Seguimos cobrando familia!",
        image_paths=[str(result_img)],
        has_media=True,
        media_types=["photo"],
        timestamp=datetime.now(UTC),
    )
    saved3 = await process_bundle(
        bundle3,
        repository=repository,
        classifier=classifier3,
        notifier=notifier3,
    )
    assert saved3 is not None
    assert saved3.category == MessageCategory.RESULTADO_SEGUIMIENTO
    assert saved3.ticket_id is None
    assert not result_img.exists()
    assert await _count_rows(db, "raw_messages") == 3
    assert await _count_rows(db, "tickets") == 2
    bot3.send_message.assert_not_awaited()

    # 4a) Image-backed VIP promo -> classified as SPAM_PROMO, saved in raw_messages, NO alert
    spam_img = make_sample_image("vip_banner.jpg", color=(200, 30, 30))
    spam_classification = ExtractedTicket(
        categoria=MessageCategory.SPAM_PROMO,
        confianza=0.99,
        es_combinada=False,
        resumen_corto="Publicidad venta de grupo VIP",
        razon_clasificacion="Promoción comercial de acceso VIP sin pick accionable.",
        selecciones=[],
    )
    bot4 = _fake_bot()
    notifier4 = TelegramNotifier(bot4, dummy_settings.owner_telegram_id, dummy_settings.timezone)
    classifier4 = PickClassifier(
        dummy_settings,
        client=_fake_gemini_client(spam_classification),
        max_retries=0,
    )
    bundle4a = IncomingBundle(
        chat_id=-100555,
        channel_title="Tipster Elite",
        message_ids=[40],
        text="Únete al VIP hoy mismo!",
        image_paths=[str(spam_img)],
        has_media=True,
        media_types=["photo"],
        timestamp=datetime.now(UTC),
    )
    saved4a = await process_bundle(
        bundle4a,
        repository=repository,
        classifier=classifier4,
        notifier=notifier4,
    )
    assert saved4a is not None
    assert saved4a.category == MessageCategory.SPAM_PROMO
    assert saved4a.ticket_id is None
    assert not spam_img.exists()
    assert await _count_rows(db, "raw_messages") == 4
    assert await _count_rows(db, "tickets") == 2
    bot4.send_message.assert_not_awaited()

    # 4b) Text-only VIP promo -> dropped by prefilter without calling Gemini
    gemini_unused = _fake_gemini_client(spam_classification)
    classifier_unused = PickClassifier(dummy_settings, client=gemini_unused, max_retries=0)
    bundle4b = IncomingBundle(
        chat_id=-100555,
        channel_title="Tipster Elite",
        message_ids=[41],
        text="Stake 10 garantizado!! Últimos cupos grupo VIP t.me/+spamlink",
        timestamp=datetime.now(UTC),
    )
    saved4b = await process_bundle(
        bundle4b,
        repository=repository,
        classifier=classifier_unused,
        notifier=notifier4,
    )
    assert saved4b is None
    gemini_unused.aio.models.generate_content.assert_not_awaited()
    bot4.send_message.assert_not_awaited()


async def test_owner_only_middleware_blocks_strangers() -> None:
    """Only OWNER_TELEGRAM_ID events may reach bot handlers."""
    middleware = OwnerOnlyMiddleware(owner_telegram_id=999000111)
    handler = AsyncMock(return_value="ok")

    stranger_event = SimpleNamespace(from_user=SimpleNamespace(id=111222333))
    no_user_event = SimpleNamespace(from_user=None)
    owner_event = SimpleNamespace(from_user=SimpleNamespace(id=999000111))

    assert await middleware(handler, stranger_event, {}) is None
    assert await middleware(handler, no_user_event, {}) is None
    handler.assert_not_awaited()

    assert await middleware(handler, owner_event, {}) == "ok"
    handler.assert_awaited_once()


async def test_feedback_few_shot_injection_and_expired_warning(
    repository: PicksRepository,
) -> None:
    """User feedback appears in classifier prompt and past events show warning banner."""
    bundle = IncomingBundle(
        chat_id=-100777,
        channel_title="Canal Feedback",
        message_ids=[1],
        text="Promo oculta de casa afiliada con bono especial",
        timestamp=datetime.now(UTC),
    )
    extracted = ExtractedTicket(
        categoria=MessageCategory.PICK_ACTIVO,
        confianza=0.55,
        resumen_corto="Posible bono afiliado",
        razon_clasificacion="Ambiguo.",
        selecciones=[
            BetSelection(
                deporte="Fútbol",
                partido="Boca vs River",
                mercado="Local",
                cuota_seleccion=2.1,
                hora_evento_iso=(datetime.now(UTC) - timedelta(hours=3)).isoformat(),
            )
        ],
    )
    saved = await repository.save_classified_bundle(bundle, extracted)
    await repository.record_feedback(saved.raw_message_id, FeedbackLabel.SPAM)
    recent = await repository.get_recent_feedback(limit=10)
    assert len(recent) == 1
    assert recent[0].user_label == FeedbackLabel.SPAM

    prompt = build_classifier_system_prompt(
        timezone_name="America/Lima",
        feedback_examples=recent,
    )
    assert "America/Lima" in prompt
    assert "Promo oculta de casa afiliada" in prompt
    assert "SPAM" in prompt

    stored = await repository.get_ticket_by_id(saved.ticket_id or 0)
    assert stored is not None
    rendered = format_ticket_html(stored, timezone_name="America/Lima")
    assert "ATENCIÓN:" in rendered
    assert isinstance(Message, type)
