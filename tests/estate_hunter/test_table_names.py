"""The aimm tables and the product tables must not fight over the same name.

The product schema (PR #5) owns a table called ``runs``. The aimm store must not create a
table of the same name: the two live in the same SQLite file, and whoever creates it
first wins, so the product schema would then be missing its columns.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from aimm_core.estate_hunter.migrations import apply_migrations, product_tables
from aimm_core.store.sqlite import SCHEMA


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def test_the_aimm_tables_do_not_use_a_product_table_name(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "aimm.db")
    conn.executescript(SCHEMA)
    names = _tables(conn)
    for table in product_tables():
        assert table not in names, f"the aimm store creates the product table {table}"


def test_the_product_migrations_run_after_the_aimm_tables(tmp_path: Path) -> None:
    # the order the engine uses: the aimm tables first, then the product ones
    conn = sqlite3.connect(tmp_path / "aimm.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    apply_migrations(conn)
    for table in product_tables():
        assert table in _tables(conn)


def test_the_runs_table_has_the_columns_the_product_schema_wants(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "aimm.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    apply_migrations(conn)
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    for column in ("source_id", "hunt_id", "tokens_in", "tokens_out", "cost_usd", "status"):
        assert column in columns, f"the runs table is missing {column}"
