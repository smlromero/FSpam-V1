PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id INTEGER NOT NULL UNIQUE,
    title TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS raw_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    telegram_msg_id INTEGER NOT NULL,
    category TEXT NOT NULL CHECK (
        category IN ('PICK_ACTIVO', 'RESULTADO_SEGUIMIENTO', 'SPAM_PROMO')
    ),
    raw_text TEXT NOT NULL DEFAULT '',
    has_media INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (channel_id, telegram_msg_id),
    FOREIGN KEY (channel_id) REFERENCES channels (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_message_id INTEGER NOT NULL UNIQUE,
    channel_id INTEGER NOT NULL,
    es_combinada INTEGER NOT NULL DEFAULT 0,
    cuota_total REAL,
    stake TEXT,
    casa_apuestas TEXT,
    resumen_corto TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDIENTE' CHECK (
        status IN ('PENDIENTE', 'APOSTADO', 'IGNORADO', 'GANADO', 'PERDIDO')
    ),
    monto_apostado REAL,
    published_at TEXT NOT NULL,
    FOREIGN KEY (raw_message_id) REFERENCES raw_messages (id) ON DELETE CASCADE,
    FOREIGN KEY (channel_id) REFERENCES channels (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS selections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL,
    deporte TEXT NOT NULL,
    liga TEXT,
    partido TEXT NOT NULL,
    mercado TEXT NOT NULL,
    cuota_seleccion REAL,
    hora_evento_iso TEXT,
    FOREIGN KEY (ticket_id) REFERENCES tickets (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_message_id INTEGER NOT NULL,
    original_category TEXT NOT NULL,
    user_label TEXT NOT NULL CHECK (user_label IN ('UTIL', 'SPAM')),
    snippet TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (raw_message_id) REFERENCES raw_messages (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_raw_messages_channel_category
    ON raw_messages (channel_id, category);

CREATE INDEX IF NOT EXISTS idx_tickets_status_published
    ON tickets (status, published_at);

CREATE INDEX IF NOT EXISTS idx_tickets_channel
    ON tickets (channel_id);

CREATE INDEX IF NOT EXISTS idx_selections_ticket
    ON selections (ticket_id);

CREATE INDEX IF NOT EXISTS idx_selections_deporte_partido
    ON selections (deporte, partido);

CREATE INDEX IF NOT EXISTS idx_feedback_created_at
    ON feedback (created_at DESC);
