"""The retention of the product tables: what is too old goes, and what is not, stays.

The hook runs from the engine's ``clean`` stage. The rules the plan settled: the listings
and their verdicts go after 90 days, the evaluations after 30, and the user's actions and
the versions of the taste rules are **never** removed.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Generator

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.repository import Repository
from aimm_core.estate_hunter.retention import (
    EVALUATION_RETENTION_DAYS,
    LISTING_RETENTION_DAYS,
    clean_product_tables,
    product_store_path,
)

DAY = 24 * 3600
NOW = 1_700_000_000.0


class FakeStore:
    """A store that writes a SQLite file."""

    def __init__(self, path: str) -> None:
        self.path = path


@pytest.fixture
def conn() -> Generator[sqlite3.Connection, None, None]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    apply_migrations(connection)
    # the evaluations table is aimm's own: it is in the same file
    connection.execute("""
        CREATE TABLE IF NOT EXISTS evaluations (
            tenant TEXT NOT NULL,
            marketplace TEXT NOT NULL,
            listing_id TEXT NOT NULL,
            item TEXT NOT NULL,
            time REAL NOT NULL,
            stage TEXT NOT NULL,
            expire_at REAL,
            record TEXT NOT NULL,
            PRIMARY KEY (tenant, marketplace, listing_id, item)
        )
        """)
    yield connection
    connection.close()


@pytest.fixture
def repo(conn: sqlite3.Connection) -> Repository:
    repository = Repository(conn)
    repository.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
    return repository


def _listing(repo: Repository, age_days: float, **extra: Any) -> int:
    listing = repo.upsert_listing(
        source_id="peoples",
        source_listing_id=f"peoples:LOT-{int(age_days * 1000)}",
        hunt_id="estate-sale",
        url=f"https://example.test/{int(age_days * 1000)}",
        title="a drill",
        content_hash=f"hash{int(age_days * 1000)}",
        **extra,
    )
    # the listing was last seen that many days before the moment the retention runs at
    seen = NOW - age_days * DAY
    repo.conn.execute(
        "UPDATE listings SET last_seen_at = ?, first_seen_at = ? WHERE id = ?",
        (seen, seen, listing["id"]),
    )
    repo.conn.commit()
    return int(listing["id"])


class TestTheDays:
    def test_the_listings_are_kept_for_ninety_days(self) -> None:
        assert LISTING_RETENTION_DAYS == 90

    def test_the_evaluations_are_kept_for_thirty_days(self) -> None:
        assert EVALUATION_RETENTION_DAYS == 30


class TestWhatGoes:
    def test_an_old_listing_goes(self, repo: Repository, conn: sqlite3.Connection) -> None:
        _listing(repo, age_days=100)

        removed = clean_product_tables(conn, now=NOW)

        assert removed["listings"] == 1
        assert repo.list_listings() == []

    def test_a_recent_listing_stays(self, repo: Repository, conn: sqlite3.Connection) -> None:
        _listing(repo, age_days=10)

        removed = clean_product_tables(conn, now=NOW)

        assert removed["listings"] == 0
        assert len(repo.list_listings()) == 1

    def test_the_verdicts_of_an_old_listing_go_with_it(
        self, repo: Repository, conn: sqlite3.Connection
    ) -> None:
        listing_id = _listing(repo, age_days=100)
        repo.add_verdict(
            listing_id=listing_id, hunt_id="estate-sale", verdict="INTEREST", confidence=0.9
        )

        removed = clean_product_tables(conn, now=NOW)

        assert removed["listings"] == 1
        assert removed["verdicts"] == 1
        assert repo.list_verdicts() == []

    def test_an_old_evaluation_goes(self, repo: Repository, conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO evaluations (tenant, marketplace, listing_id, item, time, stage, record)"
            " VALUES ('t', 'peoples', 'l1', 'drills', ?, 'evaluate', '{}')",
            (NOW - 40 * DAY,),
        )
        conn.execute(
            "INSERT INTO evaluations (tenant, marketplace, listing_id, item, time, stage, record)"
            " VALUES ('t', 'peoples', 'l2', 'drills', ?, 'evaluate', '{}')",
            (NOW - 5 * DAY,),
        )
        conn.commit()

        removed = clean_product_tables(conn, now=NOW)

        assert removed["evaluations"] == 1
        left = conn.execute("SELECT COUNT(*) FROM evaluations").fetchone()[0]
        assert left == 1


class TestWhatStays:
    def test_the_user_actions_are_never_removed(
        self, repo: Repository, conn: sqlite3.Connection
    ) -> None:
        listing_id = _listing(repo, age_days=100)
        repo.add_user_action(
            hunt_id="estate-sale", action="skip", listing_id=listing_id, created_at=0.0
        )

        clean_product_tables(conn, now=NOW)

        # the listing is gone; the correction about it stays
        assert len(repo.list_user_actions()) == 1

    def test_the_versions_of_the_rules_are_never_removed(
        self, repo: Repository, conn: sqlite3.Connection
    ) -> None:
        repo.add_rule_version(
            hunt_id="estate-sale", content="version: 1\n", source="human", created_at=0.0
        )

        clean_product_tables(conn, now=NOW)

        assert len(repo.list_rule_versions()) == 1


class TestTheStorePath:
    def test_a_sqlite_store_gives_its_path(self, tmp_path: Any) -> None:
        store = FakeStore(str(tmp_path / "estate_hunter.db"))

        assert product_store_path(store) == str(tmp_path / "estate_hunter.db")

    def test_a_store_without_a_file_gives_nothing(self) -> None:
        class NoPath:
            pass

        assert product_store_path(NoPath()) is None

    def test_an_in_memory_store_gives_nothing(self) -> None:
        assert product_store_path(FakeStore(":memory:")) is None
