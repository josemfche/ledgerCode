"""Versioned schema migrations for the SQLite ledger."""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
SCHEMA_VERSION = 10


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def get_schema_version(conn: sqlite3.Connection) -> int:
    if _table_exists(conn, "schema_version"):
        row = conn.execute(
            "SELECT version FROM schema_version WHERE id = 1"
        ).fetchone()
        if row is not None:
            return int(row["version"])

    if _table_exists(conn, "accounts"):
        return 9

    return 0


def ensure_schema(conn: sqlite3.Connection, schema_sql: str) -> int:
    """Create or upgrade the database schema without wiping existing data."""
    version = get_schema_version(conn)

    if version == 0:
        conn.executescript(schema_sql)
        conn.commit()
        return SCHEMA_VERSION

    while version < SCHEMA_VERSION:
        version += 1
        migration_path = MIGRATIONS_DIR / f"{version:03d}.sql"
        if migration_path.exists():
            conn.executescript(migration_path.read_text())

        if _table_exists(conn, "schema_version"):
            conn.execute(
                "UPDATE schema_version SET version = ? WHERE id = 1",
                (version,),
            )
        conn.commit()

    return get_schema_version(conn)
