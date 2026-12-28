"""The importer: the legacy database becomes the product tables.

The legacy database is built here from the legacy schema (the one of the legacy app's
``src/db.py``, versions 1 to 4), so the real file on bigballs is never touched.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Generator, List, Optional

import pytest

from aimm_core.estate_hunter.importer import (
    LegacyImporter,
    LegacyImportError,
    legacy_source_listing_id,
    open_legacy_readonly,
    parse_legacy_time,
)
from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.repository import Repository

# --- the legacy schema, from the legacy app's src/db.py -------------------------------------

LEGACY_V1 = """
CREATE TABLE IF NOT EXISTS monitored_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    item_url TEXT NOT NULL,
    auction_end_date TEXT NOT NULL,
    flagged_at TEXT NOT NULL,
    last_scraped_at TEXT,
    final_price REAL,
    final_price_text TEXT,
    status TEXT DEFAULT 'pending',
    error_message TEXT,
    UNIQUE(item_id)
);
CREATE TABLE IF NOT EXISTS user_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    action_type TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    created_at TEXT NOT NULL,
    processed INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS taste_rules_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    change_summary TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scrape_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    items_found INTEGER,
    items_new INTEGER,
    errors TEXT,
    refinement_ran INTEGER DEFAULT 0,
    refinement_actions_processed INTEGER DEFAULT 0,
    refinement_skipped_reason TEXT
);
"""

LEGACY_V2 = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    title TEXT,
    description TEXT,
    image_alt_text TEXT,
    price REAL,
    item_url TEXT UNIQUE,
    image_urls TEXT DEFAULT '[]',
    content_hash TEXT,
    auction_name TEXT,
    location_city TEXT,
    location_state TEXT,
    location_zip TEXT,
    distance_miles REAL,
    auction_end_date TEXT,
    results_url TEXT,
    collected_at TEXT NOT NULL,
    item_status TEXT DEFAULT 'active',
    ai_verdict TEXT DEFAULT 'PENDING',
    ai_confidence REAL,
    ai_reasoning TEXT
);
CREATE TABLE IF NOT EXISTS pending_rule_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposed_yaml TEXT NOT NULL,
    diff_summary TEXT,
    affected_items_count INTEGER,
    status TEXT DEFAULT 'pending',
    created_at TEXT NOT NULL,
    applied_at TEXT
);
"""

LEGACY_V3 = "ALTER TABLE items ADD COLUMN local_image_paths TEXT DEFAULT '[]';"

LEGACY_V4 = """
ALTER TABLE items ADD COLUMN verdict_at TEXT;
ALTER TABLE items ADD COLUMN verdict_source TEXT;
ALTER TABLE user_actions ADD COLUMN verdict_at TEXT;
ALTER TABLE user_actions ADD COLUMN verdict_source TEXT;
"""


def build_legacy_database(path: Path) -> sqlite3.Connection:
    """A legacy database, built from the legacy schema."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    for version, sql in enumerate((LEGACY_V1, LEGACY_V2, LEGACY_V3, LEGACY_V4), 1):
        conn.executescript(sql)
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, "2026-05-01T00:00:00+00:00"),
        )
    conn.commit()
    return conn


def add_item(
    conn: sqlite3.Connection,
    *,
    source: str = "peoples",
    source_id: str = "LOT-1",
    title: str = "a drill",
    description: str = "a good drill",
    price: Optional[float] = 25.0,
    url: str = "https://example.test/lot-1?ref=mail",
    verdict: str = "INTEREST",
    confidence: Optional[float] = 0.9,
    reasoning: str = "a tool",
    collected_at: str = "2026-05-01T10:00:00+00:00",
    verdict_at: Optional[str] = "2026-05-01T11:00:00+00:00",
    verdict_source: str = "ai",
    image_urls: Optional[List[str]] = None,
    local_image_paths: Optional[List[str]] = None,
) -> int:
    """One legacy item."""
    cursor = conn.execute(
        "INSERT INTO items (source, source_id, title, description, price, item_url, "
        "image_urls, content_hash, auction_name, location_city, location_state, "
        "location_zip, distance_miles, auction_end_date, collected_at, item_status, "
        "ai_verdict, ai_confidence, ai_reasoning, verdict_at, verdict_source, "
        "local_image_paths) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source,
            source_id,
            title,
            description,
            price,
            url,
            json.dumps(image_urls if image_urls is not None else ["https://example.test/1.jpg"]),
            "abc123",
            "the auction",
            "Harrisonburg",
            "VA",
            "22801",
            3.5,
            "2026-05-10T12:00:00+00:00",
            collected_at,
            "active",
            verdict,
            confidence,
            reasoning,
            verdict_at,
            verdict_source,
            json.dumps(local_image_paths if local_image_paths is not None else []),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


@pytest.fixture
def legacy(tmp_path: Path) -> Generator[sqlite3.Connection, None, None]:
    """A legacy database with three items and the rows around them."""
    conn = build_legacy_database(tmp_path / "items.db")
    add_item(conn, source_id="LOT-1", verdict="INTEREST")
    add_item(
        conn,
        source_id="LOT-2",
        title="a sofa",
        description="a big sofa",
        url="https://example.test/lot-2",
        verdict="SKIP",
        confidence=0.2,
        reasoning="too big",
    )
    add_item(
        conn,
        source_id="LOT-3",
        title="a table",
        description="a round table",
        url="https://example.test/lot-3",
        verdict="PENDING",
        confidence=None,
        reasoning="",
    )
    conn.execute(
        "INSERT INTO user_actions (item_id, action_type, old_value, new_value, created_at, "
        "processed) VALUES (1, 'reclassify', 'SKIP', 'INTEREST', "
        "'2026-05-02T09:00:00+00:00', 0)"
    )
    conn.execute(
        "INSERT INTO user_actions (item_id, action_type, old_value, new_value, created_at, "
        "processed) VALUES (2, 'monitor', NULL, NULL, '2026-05-03T09:00:00+00:00', 1)"
    )
    conn.execute(
        "INSERT INTO user_actions (item_id, action_type, old_value, new_value, created_at, "
        "processed) VALUES (99, 'reclassify', 'SKIP', 'INTEREST', "
        "'2026-05-04T09:00:00+00:00', 0)"
    )
    conn.execute(
        "INSERT INTO taste_rules_versions (version, content, change_summary, created_at) "
        "VALUES ('1', 'version: 1\npreferences:\n  include: []\n', 'the first rules', "
        "'2026-04-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO pending_rule_changes (proposed_yaml, diff_summary, affected_items_count, "
        "status, created_at) VALUES ('version: 2\n', 'more tools', 5, 'pending', "
        "'2026-05-05T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO scrape_log (source, started_at, completed_at, items_found, items_new, "
        "errors) VALUES ('peoples', '2026-05-01T05:00:00+00:00', "
        "'2026-05-01T05:10:00+00:00', 12, 3, '[]')"
    )
    conn.execute(
        "INSERT INTO monitored_items (item_id, item_url, auction_end_date, flagged_at, "
        "last_scraped_at, final_price, status) VALUES (1, 'https://example.test/lot-1', "
        "'2026-05-10T12:00:00+00:00', '2026-05-02T00:00:00+00:00', "
        "'2026-05-03T00:00:00+00:00', 40.0, 'pending')"
    )
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def repo() -> Generator[Repository, None, None]:
    """The product tables, empty."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    apply_migrations(conn)
    repository = Repository(conn)
    repository.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
    yield repository
    conn.close()


class TestTheListings:
    def test_every_legacy_item_becomes_a_listing(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.listings == 3
        assert len(repo.list_listings()) == 3

    def test_the_listing_keeps_what_the_legacy_row_had(
        self, legacy: Any, repo: Repository
    ) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        assert listing["title"] == "a drill"
        assert listing["price"] == 25.0
        assert listing["city"] == "Harrisonburg"
        assert listing["state"] == "VA"
        assert listing["auction_name"] == "the auction"
        assert listing["distance_miles"] == 3.5
        assert listing["source_id"] == "peoples"

    def test_the_url_loses_its_query_string(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        assert listing["url"] == "https://example.test/lot-1"

    def test_the_old_url_is_kept_in_the_raw_payload(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        # the raw payload is JSON, as the repository keeps it
        assert json.loads(listing["raw"])["legacy_url"] == "https://example.test/lot-1?ref=mail"

    def test_the_legacy_id_is_kept(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        assert listing["legacy_item_id"] == 1

    def test_the_images_are_kept(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        assert json.loads(listing["images"]) == ["https://example.test/1.jpg"]

    def test_the_local_copies_are_kept(self, tmp_path: Path, repo: Repository) -> None:
        legacy = build_legacy_database(tmp_path / "items.db")
        add_item(
            legacy,
            source_id="LOT-1",
            url="https://example.test/lot-1",
            local_image_paths=["peoples/LOT-1/0.jpg"],
        )
        legacy.commit()

        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        assert json.loads(listing["local_images"]) == ["peoples/LOT-1/0.jpg"]

    def test_a_native_id_that_is_empty_is_degraded(self, tmp_path: Path) -> None:
        legacy = build_legacy_database(tmp_path / "items.db")
        add_item(legacy, source_id="", url="https://example.test/lot-9")
        legacy.commit()
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        apply_migrations(conn)
        repository = Repository(conn)
        repository.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")

        report = LegacyImporter(repository).run(legacy)

        assert report.degraded == [1]
        # the identity is "legacy:<id>", and the source stays the legacy one
        assert repository.get_listing_by_identity("peoples", "legacy:1") is not None
        conn.close()


class TestTheIdMap:
    def test_every_imported_item_is_in_the_map(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.id_map == 3
        rows = repo.conn.execute("SELECT * FROM legacy_id_map ORDER BY legacy_item_id").fetchall()
        assert [int(row["legacy_item_id"]) for row in rows] == [1, 2, 3]

    def test_the_map_points_at_the_listing(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        row = repo.conn.execute(
            "SELECT listing_id FROM legacy_id_map WHERE legacy_item_id = 1"
        ).fetchone()
        assert int(row["listing_id"]) == listing["id"]


class TestTheVerdicts:
    def test_a_verdict_becomes_a_row_of_its_own(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        # the third item is PENDING: it becomes no verdict
        assert report.verdicts == 2
        assert len(repo.list_verdicts()) == 2

    def test_the_confidence_and_the_reasoning_are_copied(
        self, legacy: Any, repo: Repository
    ) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-2")
        assert listing is not None
        verdict = repo.latest_verdict(int(listing["id"]))
        assert verdict is not None
        assert verdict["verdict"] == "SKIP"
        assert verdict["confidence"] == 0.2
        assert verdict["reasoning"] == "too big"

    def test_the_evaluator_of_an_ai_verdict_is_the_batch(
        self, legacy: Any, repo: Repository
    ) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        verdict = repo.latest_verdict(int(listing["id"]))
        assert verdict is not None
        assert verdict["evaluator"] == "batched"

    def test_a_pending_verdict_becomes_no_row(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-3")
        assert listing is not None
        assert repo.latest_verdict(int(listing["id"])) is None


class TestTheRules:
    def test_the_rule_versions_are_imported(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.rule_versions == 1
        versions = repo.list_rule_versions()
        assert len(versions) == 1
        assert versions[0]["content"].startswith("version: 1")
        assert versions[0]["source"] == "human"

    def test_a_text_version_is_remapped_to_a_number(
        self, tmp_path: Path, repo: Repository
    ) -> None:
        legacy = build_legacy_database(tmp_path / "items.db")
        legacy.execute(
            "INSERT INTO taste_rules_versions (version, content, change_summary, created_at) "
            "VALUES ('v3', 'version: 3\n', 'the third', '2026-04-01T00:00:00+00:00')"
        )
        legacy.commit()

        report = LegacyImporter(repo).run(legacy)

        assert report.rule_versions == 1
        versions = repo.list_rule_versions()
        assert isinstance(versions[0]["version"], int)
        assert "v3" in versions[0]["change_summary"]

    def test_the_pending_changes_are_imported(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.pending_changes == 1
        changes = repo.list_pending_changes()
        assert len(changes) == 1
        assert changes[0]["status"] == "pending"
        assert changes[0]["affected_listings"] == 5


class TestTheUserActions:
    def test_the_actions_are_copied_row_for_row(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.user_actions == 3
        assert len(repo.list_user_actions()) == 3

    def test_a_correction_keeps_its_processed_flag(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        processed = repo.list_user_actions(processed=True)
        assert len(processed) == 1
        assert processed[0]["action"] == "watch"

    def test_an_orphan_is_kept(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.orphans == [3]
        orphan = [row for row in repo.list_user_actions() if row["listing_id"] is None]
        assert len(orphan) == 1
        assert orphan[0]["note"].startswith("orphan:")


class TestTheWatchlistAndTheRuns:
    def test_the_monitored_items_become_the_watchlist(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.watchlist == 1
        watchlist = repo.list_watchlist()
        assert len(watchlist) == 1

    def test_the_final_price_goes_to_the_listing(self, legacy: Any, repo: Repository) -> None:
        LegacyImporter(repo).run(legacy)

        listing = repo.get_listing_by_identity("peoples", "peoples:LOT-1")
        assert listing is not None
        assert listing["final_price"] == 40.0

    def test_the_scrape_log_becomes_the_runs(self, legacy: Any, repo: Repository) -> None:
        report = LegacyImporter(repo).run(legacy)

        assert report.runs == 1
        runs = repo.list_runs()
        assert len(runs) == 1
        assert runs[0]["status"] == "legacy"
        assert runs[0]["listings_seen"] == 12
        assert runs[0]["listings_new"] == 3
        assert runs[0]["source_id"] == "peoples"


class TestTheGuards:
    def test_a_database_of_an_unknown_version_is_refused(
        self, tmp_path: Path, repo: Repository
    ) -> None:
        legacy = build_legacy_database(tmp_path / "items.db")
        legacy.execute("INSERT OR REPLACE INTO schema_migrations VALUES (5, '2026-05-01')")
        legacy.commit()

        with pytest.raises(LegacyImportError):
            LegacyImporter(repo).run(legacy)

    def test_a_database_that_was_never_migrated_is_refused(
        self, tmp_path: Path, repo: Repository
    ) -> None:
        legacy = sqlite3.connect(str(tmp_path / "old.db"))
        legacy.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        legacy.commit()

        with pytest.raises(LegacyImportError):
            LegacyImporter(repo).run(legacy)

    def test_the_legacy_file_is_opened_read_only(self, tmp_path: Path) -> None:
        path = tmp_path / "items.db"
        build_legacy_database(path).close()

        conn = open_legacy_readonly(path)

        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO items (source, source_id) VALUES ('x', 'y')")
        conn.close()


class TestTheSmallThings:
    def test_a_legacy_timestamp_becomes_epoch_seconds(self) -> None:
        moment = parse_legacy_time("2026-05-01T10:00:00+00:00")

        assert moment == 1777629600.0

    def test_a_timestamp_that_cannot_be_read_is_none(self) -> None:
        assert parse_legacy_time("not a time") is None
        assert parse_legacy_time("") is None
        assert parse_legacy_time(None) is None

    def test_the_identity_is_the_source_and_the_native_id(self) -> None:
        identity, degraded = legacy_source_listing_id("Peoples", "LOT-4471", 12)

        assert identity == "peoples:LOT-4471"
        assert degraded is False

    def test_an_empty_native_id_is_degraded(self) -> None:
        identity, degraded = legacy_source_listing_id("peoples", "", 12)

        assert identity == "legacy:12"
        assert degraded is True
