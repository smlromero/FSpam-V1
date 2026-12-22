"""Validated application configuration and monitored channels loader."""

from __future__ import annotations

import json
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ChannelConfig(BaseModel):
    """Configuration entry for a single Telegram channel or private group."""

    telegram_chat_id: int
    title: str
    enabled: bool = True


class ChannelsFile(BaseModel):
    """Container schema for `config/channels.json`."""

    channels: list[ChannelConfig] = Field(default_factory=list)


class Settings(BaseSettings):
    """Application settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    tg_api_id: int
    tg_api_hash: str
    tg_session_name: str = "sessions/reader_account"
    tg_bot_token: str
    owner_telegram_id: int
    gemini_api_key: str
    gemini_model: str = "gemini-2.5-flash"
    timezone: str = "America/Lima"
    batch_window_seconds: float = Field(default=8.0, ge=0.0)
    db_path: Path = Path("data/picks.db")
    channels_config_path: Path = Path("config/channels.json")
    tmp_media_dir: Path = Path("data/tmp_media")
    log_level: str = "INFO"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        """Ensure configured timezone is a valid IANA timezone name."""
        ZoneInfo(value)
        return value

    @property
    def tzinfo(self) -> ZoneInfo:
        """Return `ZoneInfo` instance for the configured timezone."""
        return ZoneInfo(self.timezone)

    def ensure_directories(self) -> None:
        """Create required runtime directories if they do not exist."""
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        Path(self.tg_session_name).parent.mkdir(parents=True, exist_ok=True)
        self.channels_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.tmp_media_dir.mkdir(parents=True, exist_ok=True)


def load_channels(config_path: Path | str = Path("config/channels.json")) -> list[ChannelConfig]:
    """Load monitored channels from JSON file.

    Returns an empty list if the file does not exist yet. Accepts either
    `{"channels": [...]}` or a bare JSON array `[...]`.
    """
    path = Path(config_path)
    if not path.exists():
        return []

    raw_data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw_data, list):
        return [ChannelConfig.model_validate(item) for item in raw_data]
    return ChannelsFile.model_validate(raw_data).channels


def get_enabled_channels(
    config_path: Path | str = Path("config/channels.json"),
) -> list[ChannelConfig]:
    """Return only enabled channels from the channels JSON configuration."""
    return [ch for ch in load_channels(config_path) if ch.enabled]


def save_channels(
    channels: list[ChannelConfig],
    config_path: Path | str = Path("config/channels.json"),
) -> Path:
    """Persist monitored channels to JSON file with pretty UTF-8 formatting."""
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = ChannelsFile(channels=channels).model_dump(mode="json")
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def load_settings() -> Settings:
    """Load and validate a fresh `Settings` instance from the environment."""
    return Settings()
