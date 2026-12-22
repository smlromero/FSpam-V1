"""Entry point and orchestration pipeline for Telegram Picks Filter & AI Agent."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import signal
import sys
from typing import Any

from aiogram import Bot

from src.ai import PickClassifier, PicksAgent
from src.bot import TelegramNotifier, create_dispatcher
from src.core.config import Settings, get_enabled_channels, load_channels, load_settings
from src.core.schemas import IncomingBundle, MessageCategory, SavedBundleResult
from src.db import Database, PicksRepository
from src.ingestor import (
    MessageBatcher,
    ReadOnlyTelegramListener,
    cleanup_bundle_media,
    prefilter_bundle,
)

logger = logging.getLogger(__name__)


def setup_logging(level: str = "INFO") -> None:
    """Configure structured console logging without disrupting test log handlers."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger().setLevel(numeric_level)
    if numeric_level >= logging.INFO:
        logging.getLogger("telethon").setLevel(logging.WARNING)


async def process_bundle(
    bundle: IncomingBundle,
    *,
    repository: Any,
    classifier: Any,
    notifier: Any,
    cleanup_media: bool = True,
) -> SavedBundleResult | None:
    """Run one incoming bundle through prefilter, AI classification, storage, and alerts.

    Always cleans up downloaded temporary media in a `finally` block when
    `cleanup_media=True`, even if prefiltering drops the bundle or an error occurs.
    """
    try:
        prefilter_result = prefilter_bundle(bundle)
        if not prefilter_result.should_process:
            logger.info(
                "Bundle descartado por prefiltro | chat=%s (%s) msgs=%s razón=%s",
                bundle.channel_title,
                bundle.chat_id,
                bundle.message_ids,
                prefilter_result.reason,
            )
            return None

        feedback_examples = await repository.get_recent_feedback(limit=10)
        extracted = await classifier.classify(bundle, feedback_examples=feedback_examples)
        saved: SavedBundleResult = await repository.save_classified_bundle(bundle, extracted)

        logger.info(
            "Bundle procesado | chat=%s (%s) msgs=%s categoria=%s confianza=%.2f "
            "duplicado=%s ticket_id=%s",
            bundle.channel_title,
            bundle.chat_id,
            bundle.message_ids,
            extracted.categoria.value,
            extracted.confianza,
            saved.duplicate,
            saved.ticket_id,
        )

        if (
            extracted.categoria == MessageCategory.PICK_ACTIVO
            and not saved.duplicate
            and saved.ticket_id is not None
        ):
            stored_ticket = await repository.get_ticket_by_id(saved.ticket_id)
            if stored_ticket is not None:
                await notifier.notify_pick(stored_ticket)
            else:
                logger.warning(
                    "Ticket recién guardado no encontrado para notificación | ticket_id=%s",
                    saved.ticket_id,
                )

        return saved
    finally:
        if cleanup_media:
            try:
                removed = cleanup_bundle_media(bundle)
                if removed:
                    logger.debug(
                        "Archivos temporales eliminados | chat=%s msgs=%s cantidad=%d",
                        bundle.chat_id,
                        bundle.message_ids,
                        removed,
                    )
            except Exception:
                logger.exception(
                    "Error limpiando archivos temporales | chat=%s msgs=%s",
                    bundle.chat_id,
                    bundle.message_ids,
                )


async def bundle_consumer_loop(
    queue: asyncio.Queue[IncomingBundle],
    stop_event: asyncio.Event,
    *,
    repository: Any,
    classifier: Any,
    notifier: Any,
    poll_timeout: float = 0.5,
) -> None:
    """Drain incoming bundles from the queue until stopped and empty."""
    while not (stop_event.is_set() and queue.empty()):
        try:
            bundle = await asyncio.wait_for(queue.get(), timeout=poll_timeout)
        except TimeoutError:
            continue

        try:
            await process_bundle(
                bundle,
                repository=repository,
                classifier=classifier,
                notifier=notifier,
            )
        except Exception:
            logger.exception(
                "Error procesando bundle | chat=%s (%s) msgs=%s",
                bundle.channel_title,
                bundle.chat_id,
                bundle.message_ids,
            )
        finally:
            queue.task_done()


async def _maybe_await(result: Any) -> Any:
    """Await a value only if it is awaitable."""
    if inspect.isawaitable(result):
        return await result
    return result


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    """Cancel a background task if still running and suppress expected errors."""
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def run_app(settings: Settings | None = None) -> None:
    """Start the listener, bundle consumer, and private aiogram bot concurrently."""
    settings = settings or load_settings()
    settings.ensure_directories()
    setup_logging(settings.log_level)

    logger.info(
        "Iniciando Telegram Picks Filter | modelo=%s tz=%s ventana_batch=%.1fs",
        settings.gemini_model,
        settings.timezone,
        settings.batch_window_seconds,
    )

    db = Database(settings.db_path)
    await db.connect()

    bot: Bot | None = None
    dp: Any | None = None
    batcher: MessageBatcher | None = None
    listener: ReadOnlyTelegramListener | None = None
    stop_task: asyncio.Task[bool] | None = None
    listener_task: asyncio.Task[Any] | None = None
    consumer_task: asyncio.Task[None] | None = None
    polling_task: asyncio.Task[Any] | None = None
    registered_signals: list[signal.Signals] = []

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str) -> None:
        logger.info("Señal %s recibida; iniciando apagado ordenado...", sig_name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
            registered_signals.append(sig)

    try:
        repository = PicksRepository(db)
        all_channels = load_channels(settings.channels_config_path)
        await repository.sync_channels(all_channels)
        enabled_channels = get_enabled_channels(settings.channels_config_path)

        if enabled_channels:
            logger.info(
                "Canales habilitados cargados: %d (total configurados: %d)",
                len(enabled_channels),
                len(all_channels),
            )
        else:
            logger.warning(
                "No hay canales habilitados en %s. Ejecuta `python -m scripts.connect_telegram` "
                "para vincular tu cuenta y seleccionar canales.",
                settings.channels_config_path,
            )

        queue: asyncio.Queue[IncomingBundle] = asyncio.Queue()
        batcher = MessageBatcher(queue, window_seconds=settings.batch_window_seconds)
        listener = ReadOnlyTelegramListener(settings, batcher, enabled_channels)
        classifier = PickClassifier(settings)
        agent = PicksAgent(settings, repository)
        bot = Bot(token=settings.tg_bot_token)
        notifier = TelegramNotifier(
            bot,
            settings.owner_telegram_id,
            timezone_name=settings.timezone,
        )
        dp = create_dispatcher(settings, repository, agent)

        stop_task = asyncio.create_task(stop_event.wait(), name="stop-signal")
        consumer_task = asyncio.create_task(
            bundle_consumer_loop(
                queue,
                stop_event,
                repository=repository,
                classifier=classifier,
                notifier=notifier,
            ),
            name="bundle-consumer",
        )
        listener_task = asyncio.create_task(listener.start(), name="telegram-listener")
        polling_task = asyncio.create_task(
            dp.start_polling(bot, handle_signals=False),
            name="bot-polling",
        )

        active_tasks: set[asyncio.Task[Any]] = {
            stop_task,
            consumer_task,
            listener_task,
            polling_task,
        }

        while not stop_event.is_set() and active_tasks:
            done, pending = await asyncio.wait(
                active_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            active_tasks = set(pending)

            for task in done:
                if task is stop_task:
                    break

                exc = task.exception() if not task.cancelled() else None
                if exc is not None:
                    logger.error("Tarea crítica '%s' terminó con error: %s", task.get_name(), exc)
                    stop_event.set()
                    raise exc

                if task is listener_task:
                    logger.info("Tarea 'telegram-listener' finalizó sin error.")
                    continue

                if task is polling_task:
                    logger.info("Polling del bot detenido; cerrando aplicación.")
                    stop_event.set()
                    break

                if task is consumer_task:
                    logger.warning("Consumidor de bundles finalizó; cerrando aplicación.")
                    stop_event.set()
                    break
    finally:
        stop_event.set()

        if listener is not None:
            try:
                await _maybe_await(listener.stop())
            except Exception:
                logger.exception("Error deteniendo ReadOnlyTelegramListener.")

        if batcher is not None:
            try:
                await _maybe_await(batcher.stop())
            except Exception:
                logger.exception("Error deteniendo MessageBatcher.")

        await _cancel_task(listener_task)

        if consumer_task is not None and not consumer_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(consumer_task), timeout=10.0)
            except TimeoutError:
                logger.warning("Tiempo agotado drenando la cola; cancelando consumidor.")
                await _cancel_task(consumer_task)
            except Exception:
                logger.exception("Error esperando el cierre del consumidor.")

        if dp is not None and polling_task is not None and not polling_task.done():
            with contextlib.suppress(Exception):
                await dp.stop_polling()
            try:
                await asyncio.wait_for(polling_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                await _cancel_task(polling_task)

        await _cancel_task(stop_task)

        if bot is not None:
            with contextlib.suppress(Exception):
                await bot.session.close()

        with contextlib.suppress(Exception):
            await db.close()

        for sig in registered_signals:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(sig)

        logger.info("Apagado completo.")


if __name__ == "__main__":
    asyncio.run(run_app())
