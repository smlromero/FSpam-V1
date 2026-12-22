"""Shared pytest fixtures for database, settings, and media tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from PIL import Image

from src.core.config import Settings
from src.db.database import Database
from src.db.repository import PicksRepository


@pytest.fixture
def dummy_settings(tmp_path: Path) -> Settings:
    """Provide isolated test settings without requiring a real `.env`."""
    return Settings(
        _env_file=None,
        tg_api_id=123456,
        tg_api_hash="dummy_api_hash_value",
        tg_session_name=str(tmp_path / "sessions" / "reader"),
        tg_bot_token="123456:DUMMY_BOT_TOKEN_FOR_TESTS",
        owner_telegram_id=999000111,
        gemini_api_key="dummy_gemini_key",
        gemini_model="gemini-2.5-flash",
        timezone="America/Lima",
        batch_window_seconds=1.5,
        db_path=tmp_path / "data" / "picks.db",
        channels_config_path=tmp_path / "config" / "channels.json",
        tmp_media_dir=tmp_path / "tmp_media",
    )


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    """Yield a connected in-memory SQLite `Database` with schema initialized."""
    database = Database(":memory:")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
async def repository(db: Database) -> PicksRepository:
    """Yield a `PicksRepository` backed by the in-memory database."""
    return PicksRepository(db)


@pytest.fixture
def make_sample_image(tmp_path: Path):
    """Factory creating small valid JPEG files for multimodal pipeline tests."""

    def _create(name: str = "ticket.jpg", color: tuple[int, int, int] = (20, 120, 60)) -> Path:
        image_path = tmp_path / name
        image_path.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGB", (64, 64), color=color)
        img.save(image_path, format="JPEG")
        return image_path

    return _create
