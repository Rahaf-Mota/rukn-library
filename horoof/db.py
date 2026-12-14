"""SQLite access and a tiny numbered-migration runner."""
from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply every migrations/NNN_*.sql that has not been applied yet."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    applied: list[str] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if sql_file.stem in done:
            continue
        conn.executescript(sql_file.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations(version) VALUES (?)", (sql_file.stem,))
        conn.commit()
        applied.append(sql_file.stem)
    _ensure_book_columns(conn)
    return applied


def _ensure_book_columns(conn: sqlite3.Connection) -> None:
    """books.external_url (the store page of a library book). Added here, not in a numbered migration, because some
    databases already got the column by hand: SQLite has no ADD COLUMN IF NOT EXISTS."""
    if "external_url" not in {r["name"] for r in conn.execute("PRAGMA table_info(books)")}:
        conn.execute("ALTER TABLE books ADD COLUMN external_url TEXT")
        conn.commit()


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def get_db_id(conn: sqlite3.Connection) -> str:
    """A random id stored inside the database file itself. Model artifacts record it, so an artifact
    built from one database is never served for another (e.g. synthetic vs real)."""
    value = get_setting(conn, "db_id")
    if not value:
        import uuid
        value = uuid.uuid4().hex
        set_setting(conn, "db_id", value)
    return value
