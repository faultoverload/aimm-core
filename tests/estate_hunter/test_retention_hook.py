"""The retention hook in the engine's ``clean`` stage.

The product tables share the store's database, so the engine's own cleaning stage removes
what is too old from them: one writer, one file, one retention story.
"""

from __future__ import annotations

import sqlite3
from typing import Generator

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.repository import Repository
from aimm_core.estate_hunter.retention import clean_store


class StoreWithProducts:
    """A store that has the product tables in its own connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def product_connection(self) -> sqlite3.Connection:
        return self._conn


class StoreWithoutProducts:
    """A store whose data is somewhere else."""

    def product_connection(self) -> None:
        return None


@pytest.fixture
def conn() -> Generator[sqlite3.Connection, None, None]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    apply_migrations(connection)
    yield connection
    connection.close()


class TestTheHook:
    def test_an_old_listing_is_removed_through_the_store(self, conn: sqlite3.Connection) -> None:
        repo = Repository(conn)
        repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:LOT-1",
            hunt_id="estate-sale",
            url="https://example.test/1",
            title="a drill",
            content_hash="h1",
            last_seen_at=0.0,
        )

        removed = clean_store(StoreWithProducts(conn), now=1_700_000_000.0)

        assert removed == 1
        assert repo.list_listings() == []

    def test_a_store_without_product_tables_is_left_alone(self) -> None:
        # the cleaning of the engine's own tables must not fail because of ours
        assert clean_store(StoreWithoutProducts(), now=1_700_000_000.0) == 0

    def test_a_store_with_no_product_connection_is_left_alone(self) -> None:
        class Plain:
            pass

        assert clean_store(Plain(), now=1_700_000_000.0) == 0
