"""Repository layer for channels, raw messages, tickets, selections, and feedback."""

from __future__ import annotations

import asyncio
import math
import re
import unicodedata
from typing import Any

import aiosqlite

from src.core.config import ChannelConfig
from src.core.schemas import (
    ChannelSpamStats,
    ExtractedTicket,
    FeedbackExample,
    FeedbackLabel,
    IncomingBundle,
    MatchOverlap,
    MessageCategory,
    SavedBundleResult,
    StoredSelection,
    StoredTicket,
    TicketStatus,
)
from src.db.database import Database

_SEPARATOR_RE = re.compile(
    r"\s+(?:vs\.\s*|v/\s*|(?:vs|contra|[-–—])\s+)",
    flags=re.IGNORECASE,
)
_NON_WORD_SPACE_RE = re.compile(r"[^\w\s]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CLUB_PREFIXES: tuple[str, ...] = (
    "deportivo ",
    "atletico ",
    "club ",
    "fc ",
    "cf ",
    "cd ",
    "ac ",
    "sc ",
    "ca ",
    "fk ",
    "sk ",
)


def _strip_accents(text: str) -> str:
    """Decompose Unicode text via NFKD and drop combining accent marks."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def _normalize_side(side: str) -> str:
    """Normalize a single competitor name and remove common club prefixes."""
    cleaned = side.replace(".", "")
    cleaned = _NON_WORD_SPACE_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("_", " ")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""

    changed = True
    while changed:
        changed = False
        for prefix in _CLUB_PREFIXES:
            if cleaned.startswith(prefix):
                remainder = cleaned[len(prefix) :].strip()
                if len(remainder) >= 2:
                    cleaned = remainder
                    changed = True
                    break

    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def normalize_match_key(partido: str) -> str:
    """Build a canonical order-independent key for matching fixtures across channels."""
    if not partido:
        return ""

    folded = _strip_accents(partido).lower().strip()
    if not folded:
        return ""

    raw_sides = _SEPARATOR_RE.split(folded)
    normalized_sides = [
        norm for raw_side in raw_sides if (norm := _normalize_side(raw_side))
    ]
    if not normalized_sides:
        return ""

    normalized_sides.sort()
    return " vs ".join(normalized_sides)


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcard characters using backslash as the escape char."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_ticket_status(status: TicketStatus | str) -> TicketStatus:
    """Validate and coerce a ticket status enum value."""
    if isinstance(status, TicketStatus):
        return status
    if not isinstance(status, str):
        raise TypeError(f"Invalid ticket status: {status!r}")
    return TicketStatus(status.strip().upper())


def _parse_feedback_label(user_label: FeedbackLabel | str) -> FeedbackLabel:
    """Validate and coerce a feedback label enum value."""
    if isinstance(user_label, FeedbackLabel):
        return user_label
    if not isinstance(user_label, str):
        raise TypeError(f"Invalid feedback label: {user_label!r}")
    return FeedbackLabel(user_label.strip().upper())


def _date_clause(column_expr: str, value: str, operator: str) -> tuple[str, str]:
    """Build a parameterized date filter expression for YYYY-MM-DD or full ISO strings."""
    cleaned = value.strip()
    if len(cleaned) == 10:
        return (f"substr({column_expr}, 1, 10) {operator} ?", cleaned)
    return (f"{column_expr} {operator} ?", cleaned)


class PicksRepository:
    """Async repository encapsulating all parameterized SQLite operations."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._write_lock = asyncio.Lock()

    async def _upsert_channel_in_tx(
        self,
        conn: aiosqlite.Connection,
        telegram_chat_id: int,
        title: str,
        enabled: bool | None = True,
    ) -> int:
        """Upsert a channel inside an existing transaction and return its row ID."""
        if enabled is None:
            await conn.execute(
                """
                INSERT INTO channels (telegram_chat_id, title, enabled)
                VALUES (?, ?, 1)
                ON CONFLICT(telegram_chat_id) DO UPDATE SET
                    title = excluded.title
                """,
                (telegram_chat_id, title),
            )
        else:
            await conn.execute(
                """
                INSERT INTO channels (telegram_chat_id, title, enabled)
                VALUES (?, ?, ?)
                ON CONFLICT(telegram_chat_id) DO UPDATE SET
                    title = excluded.title,
                    enabled = excluded.enabled
                """,
                (telegram_chat_id, title, int(enabled)),
            )

        async with conn.execute(
            "SELECT id FROM channels WHERE telegram_chat_id = ?",
            (telegram_chat_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            raise RuntimeError(
                f"Failed to retrieve channel id after upsert for {telegram_chat_id}"
            )
        return int(row["id"])

    async def upsert_channel(
        self,
        telegram_chat_id: int,
        title: str,
        enabled: bool = True,
    ) -> int:
        """Insert or update a monitored channel and return its database ID."""
        conn = self.db.connection
        async with self._write_lock:
            try:
                channel_id = await self._upsert_channel_in_tx(
                    conn, telegram_chat_id, title, enabled=enabled
                )
                await conn.commit()
                return channel_id
            except Exception:
                await conn.rollback()
                raise

    async def sync_channels(self, channels: list[ChannelConfig]) -> None:
        """Upsert a batch of configured channels atomically."""
        conn = self.db.connection
        async with self._write_lock:
            try:
                for channel in channels:
                    await self._upsert_channel_in_tx(
                        conn,
                        channel.telegram_chat_id,
                        channel.title,
                        enabled=channel.enabled,
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def list_channels(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        """List stored channels ordered alphabetically by title."""
        conn = self.db.connection
        sql = (
            "SELECT id, telegram_chat_id, title, enabled, created_at FROM channels"
        )
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY title COLLATE NOCASE ASC, id ASC"

        async with conn.execute(sql) as cursor:
            rows = await cursor.fetchall()

        return [
            {
                "id": int(row["id"]),
                "telegram_chat_id": int(row["telegram_chat_id"]),
                "title": str(row["title"]),
                "enabled": bool(row["enabled"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    async def save_classified_bundle(
        self,
        bundle: IncomingBundle,
        extracted: ExtractedTicket,
    ) -> SavedBundleResult:
        """Persist a classified bundle atomically with duplicate detection."""
        conn = self.db.connection
        async with self._write_lock:
            try:
                # Preserve existing `enabled` flag if the channel already exists.
                channel_id = await self._upsert_channel_in_tx(
                    conn,
                    bundle.chat_id,
                    bundle.channel_title,
                    enabled=None,
                )

                primary_msg_id = bundle.primary_message_id
                async with conn.execute(
                    """
                    SELECT rm.id, rm.category, t.id AS ticket_id
                    FROM raw_messages rm
                    LEFT JOIN tickets t ON t.raw_message_id = rm.id
                    WHERE rm.channel_id = ? AND rm.telegram_msg_id = ?
                    """,
                    (channel_id, primary_msg_id),
                ) as cursor:
                    existing = await cursor.fetchone()

                if existing is not None:
                    await conn.commit()
                    return SavedBundleResult(
                        raw_message_id=int(existing["id"]),
                        channel_id=channel_id,
                        ticket_id=(
                            int(existing["ticket_id"])
                            if existing["ticket_id"] is not None
                            else None
                        ),
                        category=MessageCategory(str(existing["category"])),
                        duplicate=True,
                    )

                has_media = int(bundle.has_media or bundle.has_images)
                cursor = await conn.execute(
                    """
                    INSERT INTO raw_messages (
                        channel_id,
                        telegram_msg_id,
                        category,
                        raw_text,
                        has_media
                    )
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        channel_id,
                        primary_msg_id,
                        extracted.categoria.value,
                        bundle.text,
                        has_media,
                    ),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("Failed to obtain raw_message_id on insert")
                raw_message_id = int(cursor.lastrowid)

                ticket_id: int | None = None
                if extracted.categoria == MessageCategory.PICK_ACTIVO:
                    es_combinada = int(
                        extracted.es_combinada or len(extracted.selecciones) >= 2
                    )
                    published_at = bundle.timestamp.isoformat()
                    ticket_cursor = await conn.execute(
                        """
                        INSERT INTO tickets (
                            raw_message_id,
                            channel_id,
                            es_combinada,
                            cuota_total,
                            stake,
                            casa_apuestas,
                            resumen_corto,
                            status,
                            monto_apostado,
                            published_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            raw_message_id,
                            channel_id,
                            es_combinada,
                            extracted.cuota_total,
                            extracted.stake,
                            extracted.casa_apuestas,
                            extracted.resumen_corto,
                            TicketStatus.PENDIENTE.value,
                            None,
                            published_at,
                        ),
                    )
                    if ticket_cursor.lastrowid is None:
                        raise RuntimeError("Failed to obtain ticket_id on insert")
                    ticket_id = int(ticket_cursor.lastrowid)

                    if extracted.selecciones:
                        await conn.executemany(
                            """
                            INSERT INTO selections (
                                ticket_id,
                                deporte,
                                liga,
                                partido,
                                mercado,
                                cuota_seleccion,
                                hora_evento_iso
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            [
                                (
                                    ticket_id,
                                    sel.deporte,
                                    sel.liga,
                                    sel.partido,
                                    sel.mercado,
                                    sel.cuota_seleccion,
                                    sel.hora_evento_iso,
                                )
                                for sel in extracted.selecciones
                            ],
                        )

                await conn.commit()
                return SavedBundleResult(
                    raw_message_id=raw_message_id,
                    channel_id=channel_id,
                    ticket_id=ticket_id,
                    category=extracted.categoria,
                    duplicate=False,
                )
            except Exception:
                await conn.rollback()
                raise

    async def record_feedback(
        self,
        raw_message_id: int,
        user_label: FeedbackLabel | str,
        snippet: str | None = None,
    ) -> int:
        """Store user feedback referencing an existing `raw_messages` row."""
        label = _parse_feedback_label(user_label)
        conn = self.db.connection

        async with self._write_lock:
            try:
                async with conn.execute(
                    "SELECT category, raw_text FROM raw_messages WHERE id = ?",
                    (raw_message_id,),
                ) as cursor:
                    raw_row = await cursor.fetchone()

                if raw_row is None:
                    raise ValueError(
                        f"raw_message_id {raw_message_id} was not found"
                    )

                effective_snippet = (
                    str(raw_row["raw_text"])[:280] if snippet is None else snippet
                )
                cursor = await conn.execute(
                    """
                    INSERT INTO feedback (
                        raw_message_id,
                        original_category,
                        user_label,
                        snippet
                    )
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        raw_message_id,
                        str(raw_row["category"]),
                        label.value,
                        effective_snippet,
                    ),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("Failed to obtain feedback id on insert")
                feedback_id = int(cursor.lastrowid)
                await conn.commit()
                return feedback_id
            except Exception:
                await conn.rollback()
                raise

    async def get_recent_feedback(self, limit: int = 10) -> list[FeedbackExample]:
        """Return the most recent feedback rows, newest first."""
        if limit <= 0:
            return []
        effective_limit = min(int(limit), 100)
        conn = self.db.connection

        async with conn.execute(
            """
            SELECT
                id,
                raw_message_id,
                original_category,
                user_label,
                snippet,
                created_at
            FROM feedback
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (effective_limit,),
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            FeedbackExample(
                id=int(row["id"]),
                raw_message_id=int(row["raw_message_id"]),
                original_category=str(row["original_category"]),
                user_label=FeedbackLabel(str(row["user_label"])),
                snippet=str(row["snippet"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    async def _fetch_selections_map(
        self,
        ticket_ids: list[int],
    ) -> dict[int, list[StoredSelection]]:
        """Fetch and group ordered selections for a list of ticket IDs."""
        if not ticket_ids:
            return {}

        conn = self.db.connection
        placeholders = ", ".join("?" for _ in ticket_ids)
        sql = (
            "SELECT id, ticket_id, deporte, liga, partido, mercado, "
            "cuota_seleccion, hora_evento_iso "
            f"FROM selections WHERE ticket_id IN ({placeholders}) "
            "ORDER BY id ASC"
        )
        async with conn.execute(sql, tuple(ticket_ids)) as cursor:
            rows = await cursor.fetchall()

        grouped: dict[int, list[StoredSelection]] = {tid: [] for tid in ticket_ids}
        for row in rows:
            tid = int(row["ticket_id"])
            grouped.setdefault(tid, []).append(
                StoredSelection(
                    id=int(row["id"]),
                    ticket_id=tid,
                    deporte=str(row["deporte"]),
                    liga=str(row["liga"]) if row["liga"] is not None else None,
                    partido=str(row["partido"]),
                    mercado=str(row["mercado"]),
                    cuota_seleccion=(
                        float(row["cuota_seleccion"])
                        if row["cuota_seleccion"] is not None
                        else None
                    ),
                    hora_evento_iso=(
                        str(row["hora_evento_iso"])
                        if row["hora_evento_iso"] is not None
                        else None
                    ),
                )
            )
        return grouped

    @staticmethod
    def _row_to_stored_ticket(
        row: aiosqlite.Row,
        selections: list[StoredSelection],
    ) -> StoredTicket:
        """Convert a joined ticket/channel row and selections into `StoredTicket`."""
        return StoredTicket(
            id=int(row["id"]),
            raw_message_id=int(row["raw_message_id"]),
            channel_id=int(row["channel_id"]),
            channel_title=str(row["channel_title"]),
            telegram_chat_id=int(row["telegram_chat_id"]),
            es_combinada=bool(row["es_combinada"]),
            cuota_total=(
                float(row["cuota_total"]) if row["cuota_total"] is not None else None
            ),
            stake=str(row["stake"]) if row["stake"] is not None else None,
            casa_apuestas=(
                str(row["casa_apuestas"]) if row["casa_apuestas"] is not None else None
            ),
            resumen_corto=str(row["resumen_corto"]),
            status=TicketStatus(str(row["status"])),
            monto_apostado=(
                float(row["monto_apostado"])
                if row["monto_apostado"] is not None
                else None
            ),
            published_at=str(row["published_at"]),
            selecciones=selections,
        )

    async def get_ticket_by_id(self, ticket_id: int) -> StoredTicket | None:
        """Fetch a single ticket with channel metadata and ordered selections."""
        conn = self.db.connection
        async with conn.execute(
            """
            SELECT
                t.id,
                t.raw_message_id,
                t.channel_id,
                c.title AS channel_title,
                c.telegram_chat_id,
                t.es_combinada,
                t.cuota_total,
                t.stake,
                t.casa_apuestas,
                t.resumen_corto,
                t.status,
                t.monto_apostado,
                t.published_at
            FROM tickets t
            INNER JOIN channels c ON c.id = t.channel_id
            WHERE t.id = ?
            """,
            (ticket_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return None

        selections_map = await self._fetch_selections_map([int(row["id"])])
        return self._row_to_stored_ticket(row, selections_map.get(int(row["id"]), []))

    async def query_tickets(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        deporte: str | None = None,
        min_cuota: float | None = None,
        channel_id: int | None = None,
        channel_name: str | None = None,
        status: TicketStatus | str | None = None,
        limit: int = 50,
    ) -> list[StoredTicket]:
        """Query persisted tickets with parameterized filters and hydrated selections."""
        if limit <= 0:
            return []
        effective_limit = min(int(limit), 500)

        conditions: list[str] = []
        params: list[Any] = []

        if date_from is not None and date_from.strip():
            clause, param = _date_clause("t.published_at", date_from, ">=")
            conditions.append(clause)
            params.append(param)

        if date_to is not None and date_to.strip():
            clause, param = _date_clause("t.published_at", date_to, "<=")
            conditions.append(clause)
            params.append(param)

        if deporte is not None and deporte.strip():
            pattern = f"%{_escape_like(deporte.strip().lower())}%"
            conditions.append(
                """
                EXISTS (
                    SELECT 1 FROM selections s
                    WHERE s.ticket_id = t.id
                      AND lower(s.deporte) LIKE ? ESCAPE '\\'
                )
                """
            )
            params.append(pattern)

        if min_cuota is not None:
            conditions.append("t.cuota_total IS NOT NULL AND t.cuota_total >= ?")
            params.append(float(min_cuota))

        if channel_id is not None:
            conditions.append("t.channel_id = ?")
            params.append(int(channel_id))

        if channel_name is not None and channel_name.strip():
            pattern = f"%{_escape_like(channel_name.strip().lower())}%"
            conditions.append("lower(c.title) LIKE ? ESCAPE '\\'")
            params.append(pattern)

        if status is not None:
            parsed_status = _parse_ticket_status(status)
            conditions.append("t.status = ?")
            params.append(parsed_status.value)

        sql = (
            """
            SELECT
                t.id,
                t.raw_message_id,
                t.channel_id,
                c.title AS channel_title,
                c.telegram_chat_id,
                t.es_combinada,
                t.cuota_total,
                t.stake,
                t.casa_apuestas,
                t.resumen_corto,
                t.status,
                t.monto_apostado,
                t.published_at
            FROM tickets t
            INNER JOIN channels c ON c.id = t.channel_id
            """
        )
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY t.published_at DESC, t.id DESC LIMIT ?"
        params.append(effective_limit)

        conn = self.db.connection
        async with conn.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        if not rows:
            return []

        ticket_ids = [int(row["id"]) for row in rows]
        selections_map = await self._fetch_selections_map(ticket_ids)
        return [
            self._row_to_stored_ticket(row, selections_map.get(int(row["id"]), []))
            for row in rows
        ]

    async def find_match_overlaps(
        self,
        *,
        date_from: str | None = None,
        statuses: list[str] | None = None,
        min_channels: int = 2,
    ) -> list[MatchOverlap]:
        """Group selections by normalized match key and find cross-channel overlaps."""
        if statuses is not None and len(statuses) == 0:
            return []

        conditions: list[str] = []
        params: list[Any] = []

        if date_from is not None and date_from.strip():
            clause, param = _date_clause("t.published_at", date_from, ">=")
            conditions.append(clause)
            params.append(param)

        if statuses is not None:
            parsed_statuses = [_parse_ticket_status(s).value for s in statuses]
            placeholders = ", ".join("?" for _ in parsed_statuses)
            conditions.append(f"t.status IN ({placeholders})")
            params.extend(parsed_statuses)

        sql = (
            """
            SELECT
                t.id AS ticket_id,
                t.channel_id,
                c.title AS channel_title,
                c.telegram_chat_id,
                s.partido,
                s.mercado,
                s.cuota_seleccion,
                t.cuota_total,
                t.stake,
                t.status,
                t.published_at
            FROM selections s
            INNER JOIN tickets t ON t.id = s.ticket_id
            INNER JOIN channels c ON c.id = t.channel_id
            """
        )
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY t.published_at DESC, t.id DESC, s.id ASC"

        conn = self.db.connection
        async with conn.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        buckets: dict[str, dict[str, Any]] = {}
        for row in rows:
            partido_raw = str(row["partido"])
            norm_key = normalize_match_key(partido_raw)
            if not norm_key:
                continue

            bucket = buckets.get(norm_key)
            if bucket is None:
                bucket = {
                    "partido_display": partido_raw,
                    "channel_ids": set(),
                    "channel_titles": set(),
                    "tickets": [],
                }
                buckets[norm_key] = bucket

            bucket["channel_ids"].add(int(row["channel_id"]))
            bucket["channel_titles"].add(str(row["channel_title"]))
            bucket["tickets"].append(
                {
                    "ticket_id": int(row["ticket_id"]),
                    "channel_title": str(row["channel_title"]),
                    "telegram_chat_id": int(row["telegram_chat_id"]),
                    "partido": partido_raw,
                    "mercado": str(row["mercado"]),
                    "cuota_seleccion": (
                        float(row["cuota_seleccion"])
                        if row["cuota_seleccion"] is not None
                        else None
                    ),
                    "cuota_total": (
                        float(row["cuota_total"])
                        if row["cuota_total"] is not None
                        else None
                    ),
                    "stake": str(row["stake"]) if row["stake"] is not None else None,
                    "status": str(row["status"]),
                    "published_at": str(row["published_at"]),
                }
            )

        overlaps: list[MatchOverlap] = []
        for norm_key, bucket in buckets.items():
            channel_count = len(bucket["channel_ids"])
            if channel_count < min_channels:
                continue
            overlaps.append(
                MatchOverlap(
                    normalized_partido=norm_key,
                    partido_display=bucket["partido_display"],
                    channel_count=channel_count,
                    channels=sorted(bucket["channel_titles"]),
                    tickets=bucket["tickets"],
                )
            )

        overlaps.sort(
            key=lambda item: (-item.channel_count, item.partido_display.lower())
        )
        return overlaps

    async def update_ticket_status(
        self,
        ticket_id: int,
        status: TicketStatus | str,
        monto_apostado: float | None = None,
    ) -> StoredTicket | None:
        """Update a ticket's lifecycle status and optionally its wagered amount."""
        parsed_status = _parse_ticket_status(status)
        if monto_apostado is not None:
            amount = float(monto_apostado)
            if not math.isfinite(amount) or amount < 0:
                raise ValueError(
                    "monto_apostado must be a finite non-negative number"
                )
        else:
            amount = None

        conn = self.db.connection
        async with self._write_lock:
            try:
                if amount is None:
                    cursor = await conn.execute(
                        "UPDATE tickets SET status = ? WHERE id = ?",
                        (parsed_status.value, ticket_id),
                    )
                else:
                    cursor = await conn.execute(
                        """
                        UPDATE tickets
                        SET status = ?, monto_apostado = ?
                        WHERE id = ?
                        """,
                        (parsed_status.value, amount, ticket_id),
                    )

                if cursor.rowcount == 0:
                    await conn.rollback()
                    return None

                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

        return await self.get_ticket_by_id(ticket_id)

    async def get_channel_spam_stats(
        self,
        days: int | None = None,
    ) -> list[ChannelSpamStats]:
        """Aggregate signal-versus-spam counts per channel over an optional window."""
        params: list[Any] = []
        join_condition = "rm.channel_id = c.id"
        if days is not None:
            days_int = int(days)
            if days_int < 0:
                raise ValueError("days must be non-negative")
            join_condition += " AND rm.created_at >= datetime('now', ?)"
            params.append(f"-{days_int} days")

        sql = (
            f"""
            SELECT
                c.id AS channel_id,
                c.telegram_chat_id,
                c.title,
                c.enabled,
                COUNT(rm.id) AS total_messages,
                COALESCE(
                    SUM(CASE WHEN rm.category = 'PICK_ACTIVO' THEN 1 ELSE 0 END),
                    0
                ) AS picks_count,
                COALESCE(
                    SUM(CASE WHEN rm.category = 'RESULTADO_SEGUIMIENTO' THEN 1 ELSE 0 END),
                    0
                ) AS results_count,
                COALESCE(
                    SUM(CASE WHEN rm.category = 'SPAM_PROMO' THEN 1 ELSE 0 END),
                    0
                ) AS spam_count
            FROM channels c
            LEFT JOIN raw_messages rm ON {join_condition}
            GROUP BY c.id, c.telegram_chat_id, c.title, c.enabled
            ORDER BY c.title COLLATE NOCASE ASC, c.id ASC
            """
        )

        conn = self.db.connection
        async with conn.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        stats: list[ChannelSpamStats] = []
        for row in rows:
            total = int(row["total_messages"])
            spam = int(row["spam_count"])
            ratio = round(spam / total, 4) if total > 0 else 0.0
            stats.append(
                ChannelSpamStats(
                    channel_id=int(row["channel_id"]),
                    telegram_chat_id=int(row["telegram_chat_id"]),
                    title=str(row["title"]),
                    enabled=bool(row["enabled"]),
                    total_messages=total,
                    picks_count=int(row["picks_count"]),
                    results_count=int(row["results_count"]),
                    spam_count=spam,
                    spam_ratio=ratio,
                )
            )
        return stats
