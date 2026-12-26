"""The product schema's migrations: forward-only, idempotent, recorded in ``schema_version``.

The engine writes the product tables (``aimm_core.estate_hunter``) in the same SQLite file as
its own tables. The DDL of version 1 is in ``schema.sql``; later versions are appended here as
new ``(version, sql)`` entries, and are never edited once shipped.

Rules for a migration:

* it is **forward-only**: a database at version *n* is brought to the newest version by
  applying the migrations *n+1*, *n+2*, ...; a migration is never changed or removed;
* it is **idempotent**: applying it to a database that already has it changes nothing, so a
  run that failed half way can simply be repeated;
* it is **recorded**: its version is written to ``schema_version``, and the versions already
  there are never applied again.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import List, Tuple

__all__ = [
    "CURRENT_VERSION",
    "MIGRATIONS",
    "apply_migrations",
    "current_version",
    "product_tables",
    "schema_path",
]

# the file holding the version 1 DDL
SCHEMA_FILE = "schema.sql"

# the product tables, in the order the schema creates them
PRODUCT_TABLES: Tuple[str, ...] = (
    "hunts",
    "listings",
    "verdicts",
    "user_actions",
    "taste_rule_versions",
    "pending_rule_changes",
    "watchlist",
    "source_health",
    "runs",
    "legacy_id_map",
)


def schema_path() -> Path:
    """The path of the schema file that ships with the package."""
    return Path(__file__).with_name(SCHEMA_FILE)


def _schema_sql() -> str:
    """The version 1 DDL, read from the file that ships with the package."""
    return schema_path().read_text(encoding="utf-8")


# the migrations, by version: (version, SQL). Version 1 is the schema file.
MIGRATIONS: List[Tuple[int, str]] = [(1, _schema_sql())]

# the newest version the code knows
CURRENT_VERSION: int = max(version for version, _ in MIGRATIONS)


def product_tables() -> Tuple[str, ...]:
    """The names of the product tables the schema creates."""
    return PRODUCT_TABLES


def current_version(conn: sqlite3.Connection) -> int:
    """The version of the schema in the database, 0 when it has none.

    The version table is created when it is missing, so that a database without the product
    schema can be migrated.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "version INTEGER PRIMARY KEY, "
        "applied_at REAL NOT NULL DEFAULT (unixepoch()))"
    )
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(row[0] or 0)


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Bring the database to the newest version; the version it is at afterwards.

    Migrations already applied are skipped, so calling this again does nothing. A migration
    that fails leaves the database at the version before it: the connection's transaction is
    rolled back, and the version is not recorded.
    """
    version = current_version(conn)
    for number, sql in sorted(MIGRATIONS):
        if number <= version:
            continue
        try:
            conn.executescript(sql)
        except sqlite3.Error:
            conn.rollback()
            raise
        conn.execute(
            "INSERT OR REPLACE INTO schema_version (version, applied_at) VALUES (?, unixepoch())",
            (number,),
        )
        conn.commit()
        version = number
    return version
