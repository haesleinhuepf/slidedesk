"""Low-level SQLite schema and connection helpers for a slidedesk project."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 9

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS decks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pptx_path TEXT UNIQUE NOT NULL,
    pptx_mtime REAL NOT NULL,
    pdf_path TEXT,
    pdf_mtime REAL,
    hidden_pdf_path TEXT,
    hidden_pdf_mtime REAL,
    last_scanned REAL,
    pdf_conversion_failed INTEGER NOT NULL DEFAULT 0,
    load_failed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS slides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deck_id INTEGER NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    index_in_deck INTEGER NOT NULL,
    visible_pdf_page INTEGER,
    hidden INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '',
    UNIQUE(deck_id, index_in_deck)
);

CREATE INDEX IF NOT EXISTS idx_slides_deck ON slides(deck_id);

CREATE TABLE IF NOT EXISTS slide_clipstral_text_embeddings (
    slide_id INTEGER PRIMARY KEY REFERENCES slides(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS slide_clipstral_image_embeddings (
    slide_id INTEGER PRIMARY KEY REFERENCES slides(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    source_key TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at REAL NOT NULL
);

-- Slide type predicted from the image embedding with the same `source_key`.
CREATE TABLE IF NOT EXISTS slide_types (
    slide_id INTEGER PRIMARY KEY REFERENCES slides(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    source_key TEXT NOT NULL,
    slide_type TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS slides_fts USING fts5(
    text,
    content='slides',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS slides_ai AFTER INSERT ON slides BEGIN
    INSERT INTO slides_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS slides_ad AFTER DELETE ON slides BEGIN
    INSERT INTO slides_fts(slides_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

CREATE TRIGGER IF NOT EXISTS slides_au AFTER UPDATE ON slides BEGIN
    INSERT INTO slides_fts(slides_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO slides_fts(rowid, text) VALUES (new.id, new.text);
END;
"""


def connect(db_path: Path) -> sqlite3.Connection:
    """Open a connection to the project database, creating the schema if needed."""
    # The scan subprocess and server share this file; wait for locks instead of failing.
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 60000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_SCHEMA)
    deck_columns = {row["name"] for row in conn.execute("PRAGMA table_info(decks)")}
    for column, kind in (
        ("strip_pdf_path", "TEXT"),
        ("strip_pdf_mtime", "REAL"),
        ("pdf_conversion_failed", "INTEGER NOT NULL DEFAULT 0"),
        ("load_failed", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in deck_columns:
            conn.execute(f"ALTER TABLE decks ADD COLUMN {column} {kind}")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(slides)")}
    if "user_hidden" not in columns:
        conn.execute("ALTER TABLE slides ADD COLUMN user_hidden INTEGER")
    if "source_slide_id" not in columns:
        conn.execute("ALTER TABLE slides ADD COLUMN source_slide_id INTEGER")
    # Slide size in EMU; NULL until the deck is (re)scanned.
    for column in ("width", "height"):
        if column not in columns:
            conn.execute(f"ALTER TABLE slides ADD COLUMN {column} INTEGER")
    # Mixed (VLM description) embeddings were removed; drop their cache.
    conn.execute("DROP TABLE IF EXISTS slide_mixed_embeddings")
    # CLIP image embeddings were removed; drop their caches.
    conn.execute("DROP TABLE IF EXISTS slide_image_embeddings")
    conn.execute("DROP TABLE IF EXISTS slide_strip_image_embeddings")
    # E5 slide-text embeddings were removed; drop their cache.
    conn.execute("DROP TABLE IF EXISTS slide_embeddings")
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return conn
