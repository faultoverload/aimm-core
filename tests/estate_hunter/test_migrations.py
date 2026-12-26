"""The product schema (``estate_hunter``): its migrations, and what the tables hold.

The product tables are the engine's own (``aimm_core.estate_hunter``); the engine writes them
alongside its core tables, and the viewer reads them through the API. The migrations are
forward-only and idempotent: running them twice changes nothing the second time.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from aimm_core.estate_hunter.migrations import (
    CURRENT_VERSION,
    MIGRATIONS,
    apply_migrations,
    current_version,
    product_tables,
)


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


class TestMigrations:
    def test_a_fresh_database_gets_the_current_version(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        assert current_version(conn) == 0
        apply_migrations(conn)
        assert current_version(conn) == CURRENT_VERSION
        conn.close()

    def test_migrations_are_idempotent(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        tables_after_first = _table_names(conn)
        apply_migrations(conn)
        apply_migrations(conn)
        assert current_version(conn) == CURRENT_VERSION
        assert _table_names(conn) == tables_after_first
        conn.close()

    def test_each_migration_is_recorded_once(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        rows = conn.execute("SELECT version FROM schema_version ORDER BY version").fetchall()
        versions = [r["version"] for r in rows]
        assert versions == sorted(set(versions))
        assert versions == list(range(1, CURRENT_VERSION + 1))
        conn.close()

    def test_the_version_table_survives_a_reopened_database(self, tmp_path: Path) -> None:
        path = tmp_path / "eh.db"
        conn = _connect(path)
        apply_migrations(conn)
        conn.close()
        conn = _connect(path)
        assert current_version(conn) == CURRENT_VERSION
        # nothing to do, so nothing is written
        apply_migrations(conn)
        assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == CURRENT_VERSION
        conn.close()

    def test_migrations_are_numbered_without_gaps(self) -> None:
        versions = sorted(version for version, _ in MIGRATIONS)
        assert versions == list(range(1, len(versions) + 1))

    def test_the_migration_sql_is_not_empty(self) -> None:
        for version, sql in MIGRATIONS:
            assert sql.strip(), f"migration {version} is empty"

    def test_a_database_at_an_older_version_is_brought_forward(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        # a database at version 1: only the first migration is applied
        conn.executescript(MIGRATIONS[0][1])
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, applied_at REAL)"
        )
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (1, 0)")
        conn.commit()
        assert current_version(conn) == 1
        apply_migrations(conn)
        assert current_version(conn) == CURRENT_VERSION
        conn.close()


class TestSchema:
    def test_every_product_table_exists(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        names = _table_names(conn)
        for table in product_tables():
            assert table in names, f"the {table} table is missing"
        conn.close()

    def test_the_documented_product_tables_are_there(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        names = set(_table_names(conn))
        expected = {
            "hunts",
            "listings",
            "verdicts",
            "user_actions",
            "taste_rule_versions",
            "pending_rule_changes",
            "watchlist",
            "source_health",
            "runs",
        }
        assert expected <= names
        conn.close()

    def test_the_run_and_source_health_tables_the_counters_card_needs(self, tmp_path: Path) -> None:
        # the AI-counters card writes runs and source_health; the DDL is ours
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        runs = {r["name"] for r in conn.execute("PRAGMA table_info(runs)")}
        assert {"hunt_id", "source_id", "started_at", "finished_at", "status"} <= runs
        health = {r["name"] for r in conn.execute("PRAGMA table_info(source_health)")}
        assert {"source_id", "state", "last_success_at", "consecutive_failures"} <= health
        conn.close()

    def test_a_listing_is_unique_per_source_and_native_id(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        conn.execute(
            "INSERT INTO hunts (id, name) VALUES ('estate-sale', 'Estate sale')"
        )
        conn.execute(
            "INSERT INTO listings (source_id, source_listing_id, hunt_id, url, title, "
            "content_hash) VALUES ('peoples', 'peoples:LOT-1', 'estate-sale', "
            "'https://x/1', 'A', 'hash1')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO listings (source_id, source_listing_id, hunt_id, url, title, "
                "content_hash) VALUES ('peoples', 'peoples:LOT-1', 'estate-sale', "
                "'https://x/2', 'B', 'hash2')"
            )
        conn.close()

    def test_a_verdict_is_unique_per_listing_and_rules_version(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        conn.execute("INSERT INTO hunts (id, name) VALUES ('h', 'H')")
        conn.execute(
            "INSERT INTO listings (source_id, source_listing_id, hunt_id, url, title, "
            "content_hash) VALUES ('s', 's:1', 'h', 'https://x/1', 'A', 'hash1')"
        )
        listing_id = conn.execute("SELECT id FROM listings").fetchone()[0]
        conn.execute(
            "INSERT INTO verdicts (listing_id, hunt_id, verdict, rules_version) "
            "VALUES (?, 'h', 'INTEREST', 1)",
            (listing_id,),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO verdicts (listing_id, hunt_id, verdict, rules_version) "
                "VALUES (?, 'h', 'SKIP', 1)",
                (listing_id,),
            )
        conn.close()

    def test_foreign_keys_are_enforced(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO verdicts (listing_id, hunt_id, verdict, rules_version) "
                "VALUES (9999, 'nope', 'INTEREST', 1)"
            )
        conn.close()

    def test_a_watchlist_entry_is_unique_per_listing(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        conn.execute("INSERT INTO hunts (id, name) VALUES ('h', 'H')")
        conn.execute(
            "INSERT INTO listings (source_id, source_listing_id, hunt_id, url, title, "
            "content_hash) VALUES ('s', 's:1', 'h', 'https://x/1', 'A', 'hash1')"
        )
        listing_id = conn.execute("SELECT id FROM listings").fetchone()[0]
        conn.execute(
            "INSERT INTO watchlist (listing_id, hunt_id) VALUES (?, 'h')", (listing_id,)
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO watchlist (listing_id, hunt_id) VALUES (?, 'h')", (listing_id,)
            )
        conn.close()

    def test_source_health_holds_one_row_per_source(self, tmp_path: Path) -> None:
        conn = _connect(tmp_path / "eh.db")
        apply_migrations(conn)
        conn.execute("INSERT INTO source_health (source_id, state) VALUES ('peoples', 'ok')")
        conn.execute(
            "UPDATE source_health SET state='blocked' WHERE source_id='peoples'"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO source_health (source_id, state) VALUES ('peoples', 'ok')"
            )
        assert (
            conn.execute("SELECT state FROM source_health").fetchone()["state"] == "blocked"
        )
        conn.close()

    def test_the_schema_sql_file_matches_the_migrations(self) -> None:
        # the file is the v1 DDL; a database built from it must have the same tables as one
        # built by the migrations (the version table is bookkeeping, not product schema)
        import aimm_core.estate_hunter.migrations as migrations_module

        path = Path(migrations_module.__file__).with_name("schema.sql")
        sql = path.read_text(encoding="utf-8")
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(sql)
        from_file = set(_table_names(conn))
        conn.close()

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        apply_migrations(conn)
        from_migrations = set(_table_names(conn))
        conn.close()

        assert "schema_version" in from_migrations  # the bookkeeping table
        from_migrations.discard("schema_version")
        product = set(product_tables())
        assert product <= from_file
        assert from_file == from_migrations


def _table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]
