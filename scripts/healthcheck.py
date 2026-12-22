"""Non-destructive healthcheck script verifying config, DB, Telegram, Bot, and Gemini."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from aiogram import Bot
from google import genai
from telethon import TelegramClient

from src.core.config import Settings, load_channels, load_settings
from src.db import Database

_PLACEHOLDER_MARKERS = (
    "your_",
    "example",
    "placeholder",
    "changeme",
    "tu_",
    "123456789:abcdef",
)


class HealthReporter:
    """Track check results and print uniform `[OK]`, `[WARN]`, or `[FAIL]` lines."""

    def __init__(self) -> None:
        self.ok_count = 0
        self.warn_count = 0
        self.fail_count = 0

    def ok(self, name: str, detail: str) -> None:
        self.ok_count += 1
        print(f"[OK]   {name}: {detail}")

    def warn(self, name: str, detail: str) -> None:
        self.warn_count += 1
        print(f"[WARN] {name}: {detail}")

    def fail(self, name: str, detail: str) -> None:
        self.fail_count += 1
        print(f"[FAIL] {name}: {detail}")

    def exit_code(self) -> int:
        return 1 if self.fail_count > 0 else 0


def _sanitize_error(message: str, secrets: Iterable[str]) -> str:
    """Strip configured secret strings before displaying SDK error messages."""
    cleaned = message
    for secret in secrets:
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def _resolve_path(path: Path) -> Path:
    """Resolve relative runtime paths against the project root."""
    return path if path.is_absolute() else PROJECT_ROOT / path


def _session_file_path(session_base: Path) -> Path:
    """Return the actual SQLite `.session` file path used by Telethon."""
    if session_base.suffix == ".session":
        return session_base
    return session_base.with_suffix(".session")


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return not lowered or any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _check_settings(reporter: HealthReporter) -> Settings | None:
    """Validate `.env` presence, Settings schema, and placeholder detection."""
    env_path = PROJECT_ROOT / ".env"
    env_exists = env_path.exists()

    try:
        settings = load_settings()
    except Exception as exc:  # noqa: BLE001
        if not env_exists:
            reporter.fail(
                "Configuración (.env)",
                "No existe `.env` y faltan variables obligatorias en el entorno. "
                "Ejecuta `cp .env.example .env`.",
            )
        else:
            reporter.fail("Configuración (.env)", f"Error validando Settings: {exc}")
        return None

    placeholder_vars: list[str] = []
    if settings.tg_api_id <= 0 or settings.tg_api_id == 12345678:
        placeholder_vars.append("TG_API_ID")
    if _looks_like_placeholder(settings.tg_api_hash):
        placeholder_vars.append("TG_API_HASH")
    if _looks_like_placeholder(settings.tg_bot_token):
        placeholder_vars.append("TG_BOT_TOKEN")
    if settings.owner_telegram_id <= 0 or settings.owner_telegram_id == 987654321:
        placeholder_vars.append("OWNER_TELEGRAM_ID")
    if _looks_like_placeholder(settings.gemini_api_key):
        placeholder_vars.append("GEMINI_API_KEY")

    if placeholder_vars:
        reporter.fail(
            "Configuración (.env)",
            "Variables faltantes o con valor de ejemplo: " + ", ".join(placeholder_vars),
        )
        return settings

    if not env_exists:
        reporter.warn(
            "Configuración (.env)",
            "No se encontró archivo `.env`, pero las variables se cargaron desde el entorno "
            f"(tz={settings.timezone}, modelo={settings.gemini_model}).",
        )
    else:
        reporter.ok(
            "Configuración (.env)",
            f"Válida (tz={settings.timezone}, modelo={settings.gemini_model}, "
            f"batch={settings.batch_window_seconds}s).",
        )
    return settings


def _check_channels(settings: Settings, reporter: HealthReporter) -> None:
    """Validate `config/channels.json` and report enabled vs total count."""
    channels_path = _resolve_path(settings.channels_config_path)
    if not channels_path.exists():
        reporter.warn(
            "Canales",
            f"Aún no existe {channels_path}. Ejecuta `python -m scripts.connect_telegram`.",
        )
        return

    try:
        channels = load_channels(channels_path)
    except Exception as exc:  # noqa: BLE001
        reporter.fail("Canales", f"No se pudo leer {channels_path}: {exc}")
        return

    enabled_count = sum(1 for ch in channels if ch.enabled)
    total_count = len(channels)
    if enabled_count == 0:
        reporter.warn(
            "Canales",
            f"{enabled_count}/{total_count} habilitados en {channels_path}. "
            "No se recibirán picks hasta habilitar al menos uno.",
        )
    else:
        reporter.ok(
            "Canales",
            f"{enabled_count}/{total_count} canales habilitados en {channels_path}.",
        )


async def _check_database(settings: Settings, reporter: HealthReporter) -> None:
    """Verify SQLite initialization, WAL mode, and schema tables."""
    db_path = _resolve_path(settings.db_path) if str(settings.db_path) != ":memory:" else settings.db_path
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)

    db = Database(db_path)
    try:
        await db.connect()
        health: Any = await db.healthcheck()

        if isinstance(health, bool):
            if health:
                reporter.ok("SQLite", f"Inicializada correctamente en {db_path}.")
            else:
                reporter.fail("SQLite", f"healthcheck() devolvió False en {db_path}.")
            return

        if isinstance(health, dict):
            is_ok = bool(health.get("ok", True))
            journal_mode = health.get("journal_mode") or health.get("mode") or "desconocido"
            tables = health.get("tables")
            tables_desc = f", tablas={len(tables)}" if isinstance(tables, (list, tuple, set)) else ""
            if is_ok:
                reporter.ok(
                    "SQLite",
                    f"Conectada ({db_path}, journal={journal_mode}{tables_desc}).",
                )
            else:
                reporter.fail(
                    "SQLite",
                    f"Healthcheck reportó problema (journal={journal_mode}{tables_desc}).",
                )
            return

        if health:
            reporter.ok("SQLite", f"Conectada y saludable en {db_path}.")
        else:
            reporter.fail("SQLite", f"Resultado de healthcheck inválido en {db_path}.")
    except Exception as exc:  # noqa: BLE001
        reporter.fail("SQLite", f"Error verificando {db_path}: {exc}")
    finally:
        with contextlib.suppress(Exception):
            await db.close()


async def _check_telethon_session(
    settings: Settings,
    secrets: list[str],
    reporter: HealthReporter,
) -> None:
    """Check Telethon session file existence and authorization without interactive prompts."""
    session_base = _resolve_path(Path(settings.tg_session_name))
    session_file = _session_file_path(session_base)

    if not session_file.exists():
        reporter.fail(
            "Sesión Telethon",
            f"No existe {session_file}. Ejecuta `python -m scripts.connect_telegram`.",
        )
        return

    client = TelegramClient(str(session_base), settings.tg_api_id, settings.tg_api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            reporter.fail(
                "Sesión Telethon",
                f"La sesión {session_file} existe pero no está autorizada. "
                "Ejecuta `python -m scripts.connect_telegram`.",
            )
            return
        me = await client.get_me()
        identity = f"@{me.username}" if getattr(me, "username", None) else f"id={me.id}"
        reporter.ok("Sesión Telethon", f"Autorizada en solo lectura ({identity}).")
    except Exception as exc:  # noqa: BLE001
        reporter.fail(
            "Sesión Telethon",
            f"Error comprobando sesión: {_sanitize_error(str(exc), secrets)}",
        )
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


async def _check_bot_token(
    settings: Settings,
    secrets: list[str],
    reporter: HealthReporter,
) -> None:
    """Verify Telegram Bot API token via `get_me()` without polling or sending messages."""
    bot = Bot(token=settings.tg_bot_token)
    try:
        me = await bot.get_me()
        identity = f"@{me.username}" if me.username else f"id={me.id}"
        reporter.ok("Bot API", f"Token válido ({identity}, id={me.id}).")
    except Exception as exc:  # noqa: BLE001
        reporter.fail(
            "Bot API",
            f"No se pudo validar el bot: {_sanitize_error(str(exc), secrets)}",
        )
    finally:
        with contextlib.suppress(Exception):
            await bot.session.close()


async def _check_gemini_api(
    settings: Settings,
    secrets: list[str],
    reporter: HealthReporter,
) -> None:
    """Check Gemini API connectivity and model availability via `models.get()`."""
    client = genai.Client(api_key=settings.gemini_api_key)
    try:
        model_info = await client.aio.models.get(model=settings.gemini_model)
        model_name = getattr(model_info, "name", None) or settings.gemini_model
        reporter.ok("Gemini API", f"Conectividad OK (modelo={model_name}).")
    except Exception as exc:  # noqa: BLE001
        reporter.fail(
            "Gemini API",
            f"Error consultando el modelo '{settings.gemini_model}': "
            f"{_sanitize_error(str(exc), secrets)}",
        )
    finally:
        aio_client = getattr(client, "aio", None)
        if aio_client is not None and hasattr(aio_client, "aclose"):
            with contextlib.suppress(Exception):
                await aio_client.aclose()


async def run_healthcheck() -> int:
    """Run all non-destructive health checks and return exit code (0=ok, 1=fail)."""
    print("=== Diagnóstico del sistema (modo no destructivo) ===\n")
    reporter = HealthReporter()

    settings = _check_settings(reporter)
    if settings is None:
        print(
            f"\nResumen: {reporter.ok_count} OK, {reporter.warn_count} WARN, "
            f"{reporter.fail_count} FAIL"
        )
        return reporter.exit_code()

    secrets = [settings.tg_api_hash, settings.tg_bot_token, settings.gemini_api_key]

    _check_channels(settings, reporter)
    await _check_database(settings, reporter)
    await _check_telethon_session(settings, secrets, reporter)
    await _check_bot_token(settings, secrets, reporter)
    await _check_gemini_api(settings, secrets, reporter)

    print(
        f"\nResumen: {reporter.ok_count} OK, {reporter.warn_count} WARN, "
        f"{reporter.fail_count} FAIL"
    )
    return reporter.exit_code()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_healthcheck()))
