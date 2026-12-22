"""Asistente interactivo CLI para conectar la cuenta de lectura de Telegram."""

from __future__ import annotations

import asyncio
import getpass
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from src.core.config import ChannelConfig, load_channels, save_channels

_PLACEHOLDER_HASH_TOKENS = (
    "your_",
    "example",
    "placeholder",
    "changeme",
    "tu_api_hash",
    "aqui",
)


def _read_dotenv(env_path: Path) -> dict[str, str]:
    """Read key-value pairs from a `.env` file without requiring unrelated variables."""
    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        values[key] = value
    return values


def _resolve_path(raw_path: str) -> Path:
    """Resolve relative paths against the project root."""
    path = Path(raw_path)
    return path if path.is_absolute() else PROJECT_ROOT / path


def _is_placeholder_hash(value: str) -> bool:
    """Return True if `TG_API_HASH` is missing, too short, or still an example value."""
    normalized = value.strip().lower()
    if len(normalized) < 16:
        return True
    return any(token in normalized for token in _PLACEHOLDER_HASH_TOKENS)


def _load_telegram_credentials() -> tuple[int, str, Path, Path] | None:
    """Validate `.env` and extract Telegram MTProto credentials and paths."""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        print("[FAIL] No se encontró el archivo `.env` en la raíz del proyecto.")
        print("       Crea uno ejecutando: cp .env.example .env")
        print("       Luego completa TG_API_ID y TG_API_HASH desde https://my.telegram.org")
        return None

    dotenv_values = _read_dotenv(env_path)

    def _get(name: str, default: str = "") -> str:
        return os.environ.get(name) or dotenv_values.get(name) or default

    raw_api_id = _get("TG_API_ID").strip()
    raw_api_hash = _get("TG_API_HASH").strip()

    if not raw_api_id.isdigit():
        print("[FAIL] TG_API_ID falta o no es un número entero válido en `.env`.")
        return None

    api_id = int(raw_api_id)
    if api_id <= 0 or api_id == 12345678:
        print("[FAIL] TG_API_ID aún tiene el valor de ejemplo (12345678) o no es válido.")
        print("       Obtén tus credenciales reales en https://my.telegram.org")
        return None

    if _is_placeholder_hash(raw_api_hash):
        print("[FAIL] TG_API_HASH falta o conserva un valor de ejemplo en `.env`.")
        print("       Obtén tus credenciales reales en https://my.telegram.org")
        return None

    session_name = _get("TG_SESSION_NAME", "sessions/reader_account").strip()
    channels_raw = _get("CHANNELS_CONFIG_PATH", "config/channels.json").strip()

    return api_id, raw_api_hash, _resolve_path(session_name), _resolve_path(channels_raw)


def _describe_dialog_type(dialog: object) -> str:
    """Classify a Telethon dialog into Canal, Supergrupo, or Grupo."""
    is_channel = bool(getattr(dialog, "is_channel", False))
    entity = getattr(dialog, "entity", None)
    if is_channel and bool(getattr(entity, "megagroup", False)):
        return "Supergrupo"
    if is_channel:
        return "Canal"
    return "Grupo"


def _parse_selection(raw_input: str, total: int) -> list[int] | None:
    """Parse user input like `1,3,5`, `2-4`, `todos`, or `ninguno` into 0-based indices."""
    normalized = raw_input.strip().lower()
    if not normalized:
        return None
    if normalized in ("ninguno", "none", "0"):
        return []
    if normalized in ("todos", "all", "*"):
        return list(range(total))

    selected: list[int] = []
    seen: set[int] = set()
    tokens = [tok for tok in normalized.replace(",", " ").split() if tok]

    for token in tokens:
        if "-" in token:
            parts = token.split("-", 1)
            if not (parts[0].isdigit() and parts[1].isdigit()):
                return None
            start, end = int(parts[0]), int(parts[1])
            if start < 1 or end < start or end > total:
                return None
            candidates = range(start, end + 1)
        else:
            if not token.isdigit():
                return None
            number = int(token)
            if number < 1 or number > total:
                return None
            candidates = range(number, number + 1)

        for number in candidates:
            idx = number - 1
            if idx not in seen:
                seen.add(idx)
                selected.append(idx)

    return selected


async def _interactive_login(client: TelegramClient) -> bool:
    """Authenticate the Telethon session interactively using strictly read-only auth calls."""
    print("\nNo hay una sesión autorizada todavía. Inicia sesión en modo solo lectura.")
    phone = input("Número de teléfono (con código de país, ej. +51999888777): ").strip()
    if not phone:
        print("[FAIL] Número de teléfono vacío. Abortando.")
        return False

    try:
        await client.send_code_request(phone)
    except PhoneNumberInvalidError:
        print("[FAIL] Número de teléfono inválido. Incluye el código de país (ej. +51...).")
        return False
    except FloodWaitError as exc:
        print(f"[FAIL] Telegram pidió esperar {exc.seconds}s antes de reintentar.")
        return False

    for attempt in range(1, 4):
        code = input("Código de verificación enviado por Telegram: ").strip()
        if not code:
            print("  Código vacío; intenta nuevamente.")
            continue
        try:
            await client.sign_in(phone=phone, code=code)
            return True
        except PhoneCodeInvalidError:
            print(f"  Código incorrecto (intento {attempt}/3).")
        except SessionPasswordNeededError:
            print("\nTu cuenta tiene verificación en dos pasos (2FA).")
            for pwd_attempt in range(1, 4):
                password = getpass.getpass("Contraseña 2FA (no se mostrará en pantalla): ")
                try:
                    await client.sign_in(password=password)
                    return True
                except PasswordHashInvalidError:
                    print(f"  Contraseña 2FA incorrecta (intento {pwd_attempt}/3).")
            print("[FAIL] Demasiados intentos fallidos de contraseña 2FA.")
            return False
        except FloodWaitError as exc:
            print(f"[FAIL] Telegram pidió esperar {exc.seconds}s antes de reintentar.")
            return False

    print("[FAIL] Demasiados intentos fallidos con el código de verificación.")
    return False


async def run_wizard() -> int:
    """Execute the interactive Telegram connection and channel selection wizard."""
    print("=== Asistente de conexión de Telegram (modo solo lectura) ===\n")

    credentials = _load_telegram_credentials()
    if credentials is None:
        return 1

    api_id, api_hash, session_path, channels_path = credentials
    session_path.parent.mkdir(parents=True, exist_ok=True)
    channels_path.parent.mkdir(parents=True, exist_ok=True)

    client = TelegramClient(str(session_path), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            authorized = await _interactive_login(client)
            if not authorized:
                return 1

        me = await client.get_me()
        identity = f"@{me.username}" if getattr(me, "username", None) else f"id={me.id}"
        print(f"\n[OK] Cuenta conectada: {identity} (esta sesión NO enviará mensajes).")

        print("\nLeyendo tus canales y grupos disponibles...")
        dialogs = [
            dialog
            async for dialog in client.iter_dialogs()
            if dialog.is_channel or dialog.is_group
        ]

        if not dialogs:
            print("[WARN] No se encontraron canales ni grupos en tu cuenta.")
            save_channels([], channels_path)
            print(f"Se guardó una lista vacía en {channels_path}.")
            return 0

        existing_enabled = {
            ch.telegram_chat_id for ch in load_channels(channels_path) if ch.enabled
        }

        print(f"\nCanales y grupos encontrados ({len(dialogs)}):")
        print("-" * 78)
        for idx, dialog in enumerate(dialogs, start=1):
            kind = _describe_dialog_type(dialog)
            title = dialog.name or "(Sin título)"
            marker = " [ya activo]" if dialog.id in existing_enabled else ""
            print(f"{idx:>3}. [{kind:<10}] {dialog.id:>15} | {title}{marker}")
        print("-" * 78)

        while True:
            raw_choice = input(
                "\nElige los números a monitorear (ej. 1,3,5 | 2-4 | todos | ninguno): "
            )
            indices = _parse_selection(raw_choice, len(dialogs))
            if indices is not None:
                break
            print(
                f"  Entrada inválida. Usa índices entre 1 y {len(dialogs)}, "
                "'todos' o 'ninguno'."
            )

        selected_channels = [
            ChannelConfig(
                telegram_chat_id=int(dialogs[i].id),
                title=(dialogs[i].name or str(dialogs[i].id)).strip(),
                enabled=True,
            )
            for i in indices
        ]

        saved_path = save_channels(selected_channels, channels_path)
        print(f"\n[OK] Se guardaron {len(selected_channels)} canal(es) en: {saved_path}")
        for channel in selected_channels:
            print(f"     - {channel.title} ({channel.telegram_chat_id})")
        print("\nSiguiente paso recomendado: python -m scripts.healthcheck")
        return 0
    finally:
        await client.disconnect()


def main() -> int:
    """CLI entrypoint handling clean cancellation."""
    try:
        return asyncio.run(run_wizard())
    except (KeyboardInterrupt, EOFError):
        print("\nOperación cancelada por el usuario. No se guardaron cambios nuevos.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
