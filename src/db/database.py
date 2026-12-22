"""Async SQLite connection lifecycle and schema initialization."""

from __future__ import annotations

from pathlib import Path
from types import TracebackType
from typing import Any, Self

import aiosqlite

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
REQUIRED_TABLES: tuple[str, ...] = (
    "channels",
    "raw_messages",
    "tickets",
    "selections",
    "feedback",
)


def _is_memory_path(db_path: str) -> bool:
    """Return True if the SQLite path refers to an in-memory database."""
    return db_path == ":memory:" or db_path.startswith("file::memory:")


class Database:
    """Manages an async `aiosqlite` connection, WAL configuration, and schema."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path_str = str(db_path)
        self._is_memory = _is_memory_path(self._db_path_str)
        self.db_path: str | Path = (
            self._db_path_str if self._is_memory else Path(db_path)
        )
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> aiosqlite.Connection:
        """Open the SQLite connection, apply pragmas, and ensure schema exists."""
        if self._conn is not None:
            return self._conn

        if not self._is_memory:
            Path(self._db_path_str).parent.mkdir(parents=True, exist_ok=True)

        conn = await aiosqlite.connect(
            self._db_path_str,
            uri=self._db_path_str.startswith("file:"),
        )
        try:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON;")
            if not self._is_memory:
                await conn.execute("PRAGMA journal_mode = WAL;")
                await conn.execute("PRAGMA synchronous = NORMAL;")

            schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
            await conn.executescript(schema_sql)
            await conn.execute("PRAGMA foreign_keys = ON;")
            await conn.commit()
        except Exception:
            await conn.close()
            raise

        self._conn = conn
        return conn

    async def close(self) -> None:
        """Close the underlying SQLite connection if currently open."""
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            await conn.close()

    @property
    def connection(self) -> aiosqlite.Connection:
        """Return the active `aiosqlite.Connection`, or raise if disconnected."""
        if self._conn is None:
            raise RuntimeError(
                "Database is not connected. Call `await db.connect()` first."
            )
        return self._conn

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def healthcheck(self) -> dict[str, Any]:
        """Verify query execution, pragmas, and presence of required tables."""
        conn = self.connection

        async with conn.execute("SELECT 1;") as cursor:
            await cursor.fetchone()

        async with conn.execute("PRAGMA journal_mode;") as cursor:
            journal_row = await cursor.fetchone()
            journal_mode = str(journal_row[0]) if journal_row else ""

        async with conn.execute("PRAGMA foreign_keys;") as cursor:
            fk_row = await cursor.fetchone()
            foreign_keys = bool(fk_row[0]) if fk_row else False

        async with conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table';"
        ) as cursor:
            table_rows = await cursor.fetchall()

        existing_tables = {str(row["name"]) for row in table_rows}
        missing_tables = [t for t in REQUIRED_TABLES if t not in existing_tables]

        return {
            "ok": not missing_tables,
            "db_path": self._db_path_str,
            "journal_mode": journal_mode,
            "foreign_keys": foreign_keys,
            "tables": sorted(existing_tables),
            "missing_tables": missing_tables,
        }
