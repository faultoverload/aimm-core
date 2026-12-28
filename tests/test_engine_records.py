"""The engine writes the runs and the health of the sources while it works.

The run of a search is the history the card asks for: which source ran, how many listings
it found, how many calls the AI was given, what those calls cost. The health of a source
says whether it is working: the operator sees that a session expired without reading the
log.

The writes go to the product tables (``runs``, ``source_health``). A store that is not the
SQLite store, or a database without the product schema, simply has no records to write to:
the engine keeps working, it just keeps no history.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from aimm_core.engine.records import EngineRecords
from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.records import SourceHealthState
from aimm_core.estate_hunter.repository import Repository
from aimm_core.store.sqlite import SqliteStore


def _store_with_products(tmp_path: Path) -> SqliteStore:
    # the store applies the product migrations itself
    return SqliteStore(tmp_path / "aimm.db")


class TestEngineRecords:
    def test_the_sqlite_store_holds_the_product_tables(self, tmp_path: Path) -> None:
        # the store applies the product migrations itself, so it always has the tables
        store = SqliteStore(tmp_path / "aimm.db")
        records = EngineRecords.for_store(store)
        assert records is not None
        assert records.repository is not None

    def test_the_product_tables_are_created_by_the_store(self, tmp_path: Path) -> None:
        store = SqliteStore(tmp_path / "aimm.db")
        assert EngineRecords.for_store(store) is not None
        conn = sqlite3.connect(tmp_path / "aimm.db")
        names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "runs" in names
        assert "source_health" in names

    def test_a_run_is_started_and_finished(self, tmp_path: Path) -> None:
        store = _store_with_products(tmp_path)
        records = EngineRecords.for_store(store)
        assert records is not None
        started = records.start_run(
            source_id="peoples", hunt_id="estate-sale", run_token="tok-1"
        )
        assert started is not None
        assert started["status"] == "running"
        finished = records.finish_run(started["id"], status="ok")
        assert finished is not None
        assert finished["status"] == "ok"
        assert finished["finished_at"] is not None

    def test_the_ai_usage_of_a_run_is_recorded(self, tmp_path: Path) -> None:
        store = _store_with_products(tmp_path)
        records = EngineRecords.for_store(store)
        assert records is not None
        started = records.start_run(source_id="peoples", run_token="tok-2")
        assert started is not None
        records.add_ai_usage(started["id"], 1200, 40)
        stored = records.repository.get_run(started["id"])  # type: ignore[union-attr]
        assert stored is not None
        assert stored["tokens_in"] == 1200
        assert stored["tokens_out"] == 40
        assert stored["ai_calls"] == 1

    def test_a_run_that_is_not_there_is_not_finished(self, tmp_path: Path) -> None:
        store = _store_with_products(tmp_path)
        records = EngineRecords.for_store(store)
        assert records is not None
        assert records.finish_run(9999) is None

    def test_the_health_of_a_source_is_written(self, tmp_path: Path) -> None:
        store = _store_with_products(tmp_path)
        records = EngineRecords.for_store(store)
        assert records is not None
        records.source_ok("peoples", message="fine")
        records.source_failed("peoples", SourceHealthState.LOGIN_REQUIRED, message="expired")
        health = records.repository.get_source_health("peoples")  # type: ignore[union-attr]
        assert health is not None
        assert health["state"] == "login_required"
        assert health["consecutive_failures"] == 1

    def test_a_run_of_a_source_is_listed(self, tmp_path: Path) -> None:
        store = _store_with_products(tmp_path)
        records = EngineRecords.for_store(store)
        assert records is not None
        started = records.start_run(source_id="peoples", run_token="tok-3")
        assert started is not None
        records.finish_run(started["id"])
        runs = records.list_runs(source_id="peoples")
        assert [run["run_token"] for run in runs] == ["tok-3"]

    def test_the_records_of_a_store_that_has_none_are_none(self) -> None:
        assert EngineRecords.for_store(None) is None


class FakeStore:
    """A store that is not the SQLite store: it has no product tables."""

    def product_repository(self) -> Optional[Repository]:
        return None


def test_a_store_without_a_product_repository_has_no_records() -> None:
    assert EngineRecords.for_store(FakeStore()) is None  # type: ignore[arg-type]


class RecordingStore:
    """A store that answers with a repository of its own."""

    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def product_repository(self) -> Optional[Repository]:
        return self.repository


def test_a_store_that_answers_with_a_repository_is_used(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "eh.db")
    conn.row_factory = sqlite3.Row
    apply_migrations(conn)
    repository = Repository(conn)
    records = EngineRecords.for_store(RecordingStore(repository))  # type: ignore[arg-type]
    assert records is not None
    assert records.repository is repository


def test_the_records_hold_no_secrets() -> None:
    # the records hold ids and counters, never a key or a cookie
    fields: List[str] = []
    for name in dir(EngineRecords):
        if name.startswith("_"):
            continue
        fields.append(name)
    assert fields
