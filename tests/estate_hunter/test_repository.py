"""The repository: what the engine writes into the product tables, and reads back.

The repository is the only way into the product tables (besides the migrations and the legacy
importer). It owns the dedup scheme of A1 section 4.3: a listing is identified by its source
and its native id, and two listings of the same item on two sites share a content hash.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.repository import (
    LISTING_RETENTION_DAYS,
    USER_ACTION_RETENTION_DAYS,
    Repository,
    content_hash,
    listing_identity,
    normalize_url,
)


@pytest.fixture
def repo(tmp_path: Path) -> Repository:
    conn = sqlite3.connect(tmp_path / "eh.db")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    apply_migrations(conn)
    return Repository(conn)


class TestDedup:
    def test_the_content_hash_normalises_the_title_and_description(self) -> None:
        # the legacy scheme: lower case, whitespace collapsed, first 500 characters
        assert content_hash("A  Title", "Some Description") == content_hash(
            "a title", "some description"
        )

    def test_the_content_hash_differs_for_different_text(self) -> None:
        assert content_hash("A", "one") != content_hash("A", "two")

    def test_the_content_hash_only_looks_at_the_first_500_characters(self) -> None:
        long_a = "x" * 500 + "tail a"
        long_b = "x" * 500 + "tail b"
        assert content_hash("T", long_a) == content_hash("T", long_b)

    def test_the_url_is_stripped_of_its_query_string(self) -> None:
        assert normalize_url("https://x/1?a=1&b=2") == "https://x/1"

    def test_the_listing_identity_is_source_and_native_id(self) -> None:
        assert listing_identity("peoples", "LOT-4471") == "peoples:LOT-4471"


class TestHunts:
    def test_a_hunt_is_added_and_read_back(self, repo: Repository) -> None:
        repo.add_hunt("estate-sale", "Estate sale", tenant="estate-sale", item="computers")
        hunt = repo.get_hunt("estate-sale")
        assert hunt is not None
        assert hunt["name"] == "Estate sale"
        assert hunt["tenant"] == "estate-sale"
        assert hunt["item"] == "computers"
        assert hunt["enabled"] == 1

    def test_a_hunt_that_is_not_there_is_none(self, repo: Repository) -> None:
        assert repo.get_hunt("nope") is None

    def test_the_hunts_are_listed(self, repo: Repository) -> None:
        repo.add_hunt("b", "B")
        repo.add_hunt("a", "A")
        assert [h["id"] for h in repo.list_hunts()] == ["a", "b"]

    def test_adding_a_hunt_twice_updates_it(self, repo: Repository) -> None:
        repo.add_hunt("h", "H", max_price=100.0)
        repo.add_hunt("h", "H2", max_price=200.0)
        assert len(repo.list_hunts()) == 1
        hunt = repo.get_hunt("h")
        assert hunt is not None
        assert hunt["name"] == "H2"
        assert hunt["max_price"] == 200.0

    def test_a_hunt_can_be_disabled(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        repo.set_hunt_enabled("h", False)
        hunt = repo.get_hunt("h")
        assert hunt is not None and hunt["enabled"] == 0


class TestListings:
    def test_a_new_listing_is_inserted_and_read_back(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:LOT-1",
            hunt_id="h",
            url="https://peoples/1?ref=x",
            title="A monitor",
            description="a nice monitor",
            price=120.0,
            currency="USD",
            content_hash=content_hash("A monitor", "a nice monitor"),
        )
        assert listing is not None
        assert listing["id"] > 0
        assert listing["url"] == "https://peoples/1"  # the query string is stripped
        assert listing["is_new"] is True

    def test_the_same_listing_is_updated_not_duplicated(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:LOT-1",
            hunt_id="h",
            url="https://peoples/1",
            title="A monitor",
            content_hash="abc",
        )
        again = repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:LOT-1",
            hunt_id="h",
            url="https://peoples/1",
            title="A monitor (price drop)",
            price=90.0,
            content_hash="abc",
        )
        assert again is not None
        assert again["is_new"] is False
        assert len(repo.list_listings(hunt_id="h")) == 1
        stored = repo.get_listing(again["id"])
        assert stored is not None
        assert stored["title"] == "A monitor (price drop)"
        assert stored["price"] == 90.0

    def test_the_same_item_on_two_sites_is_two_listings(self, repo: Repository) -> None:
        # the rule: first sighting wins; the content hash links them, it never suppresses one
        repo.add_hunt("h", "H")
        digest = content_hash("Same item", "the same")
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            hunt_id="h",
            url="https://peoples/1",
            title="Same item",
            content_hash=digest,
        )
        repo.upsert_listing(
            source_id="facebook",
            source_listing_id="facebook:2",
            hunt_id="h",
            url="https://facebook/2",
            title="Same item",
            content_hash=digest,
        )
        assert len(repo.list_listings(hunt_id="h")) == 2
        duplicates = repo.duplicates_of(1)
        assert [d["id"] for d in duplicates] == [2]

    def test_the_listings_are_filtered_by_hunt_and_source(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            hunt_id="h",
            url="https://peoples/1",
            title="A",
            content_hash="a",
        )
        repo.upsert_listing(
            source_id="facebook",
            source_listing_id="facebook:2",
            hunt_id="h",
            url="https://facebook/2",
            title="B",
            content_hash="b",
        )
        assert len(repo.list_listings(hunt_id="h", source_id="peoples")) == 1
        assert len(repo.list_listings(hunt_id="h")) == 2

    def test_the_local_images_are_kept_with_the_listing(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            hunt_id="h",
            url="https://peoples/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.set_local_images(listing["id"], ["peoples/1/0.jpg"])
        stored = repo.get_listing(listing["id"])
        assert stored is not None
        assert stored["local_images"] == '["peoples/1/0.jpg"]'

    def test_the_content_hash_is_computed_when_not_given(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            hunt_id="h",
            url="https://peoples/1",
            title="A monitor",
            description="a nice monitor",
        )
        assert listing is not None
        assert listing["content_hash"] == content_hash("A monitor", "a nice monitor")

    def test_the_zip_code_is_kept(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="peoples",
            source_listing_id="peoples:1",
            hunt_id="h",
            url="https://peoples/1",
            title="A",
            content_hash="a",
            city="Austin",
            state="TX",
            zip_code="78701",
        )
        assert listing is not None
        assert listing["zip"] == "78701"
        assert listing["city"] == "Austin"
        assert listing["state"] == "TX"


class TestVerdicts:
    def test_a_verdict_is_written_and_read_back(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        verdict = repo.add_verdict(
            listing_id=listing["id"],
            hunt_id="h",
            verdict="INTEREST",
            confidence=0.9,
            reasoning="a good monitor",
            rules_version=1,
            model="deepseek-v4-pro",
            evaluator="batched",
            tokens_in=100,
            tokens_out=20,
            cost_usd=0.0,
        )
        assert verdict["verdict"] == "INTEREST"
        assert verdict["tokens_in"] == 100
        assert len(repo.list_verdicts(hunt_id="h")) == 1

    def test_a_verdict_under_the_same_rules_version_is_replaced(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.add_verdict(listing_id=listing["id"], hunt_id="h", verdict="SKIP", rules_version=1)
        repo.add_verdict(
            listing_id=listing["id"], hunt_id="h", verdict="INTEREST", rules_version=1
        )
        verdicts = repo.list_verdicts(hunt_id="h")
        assert len(verdicts) == 1
        assert verdicts[0]["verdict"] == "INTEREST"

    def test_a_verdict_under_another_rules_version_is_kept(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.add_verdict(listing_id=listing["id"], hunt_id="h", verdict="SKIP", rules_version=1)
        repo.add_verdict(
            listing_id=listing["id"], hunt_id="h", verdict="INTEREST", rules_version=2
        )
        assert len(repo.list_verdicts(hunt_id="h")) == 2

    def test_the_latest_verdict_of_a_listing_is_the_one_shown(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.add_verdict(listing_id=listing["id"], hunt_id="h", verdict="SKIP", rules_version=1)
        repo.add_verdict(
            listing_id=listing["id"], hunt_id="h", verdict="INTEREST", rules_version=2
        )
        latest = repo.latest_verdict(listing["id"])
        assert latest is not None
        assert latest["verdict"] == "INTEREST"


class TestUserActions:
    def test_an_action_is_written_and_read_back(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        action = repo.add_user_action(
            listing_id=listing["id"],
            hunt_id="h",
            action="interest",
            note="was=SKIP",
        )
        assert action["processed"] == 0
        assert len(repo.list_user_actions(hunt_id="h", processed=False)) == 1

    def test_an_action_can_be_marked_processed(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        action = repo.add_user_action(listing_id=listing["id"], hunt_id="h", action="interest")
        repo.mark_actions_processed([action["id"]])
        assert repo.list_user_actions(hunt_id="h", processed=False) == []
        assert len(repo.list_user_actions(hunt_id="h")) == 1

    def test_actions_are_read_since_a_time(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.add_user_action(
            listing_id=listing["id"], hunt_id="h", action="interest", created_at=100.0
        )
        repo.add_user_action(
            listing_id=listing["id"], hunt_id="h", action="skip", created_at=200.0
        )
        recent = repo.list_user_actions(hunt_id="h", since=150.0)
        assert len(recent) == 1
        assert recent[0]["action"] == "skip"


class TestWatchlist:
    def test_a_listing_is_watched(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        entry = repo.watch(listing["id"], hunt_id="h", note="a bargain")
        assert entry["note"] == "a bargain"
        assert entry["alert_on_price_drop"] == 1
        assert len(repo.list_watchlist(hunt_id="h")) == 1

    def test_watching_twice_keeps_one_entry(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.watch(listing["id"], hunt_id="h")
        repo.watch(listing["id"], hunt_id="h", note="again")
        entries = repo.list_watchlist(hunt_id="h")
        assert len(entries) == 1
        assert entries[0]["note"] == "again"

    def test_a_listing_is_unwatched(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        listing = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="A",
            content_hash="a",
        )
        assert listing is not None
        repo.watch(listing["id"], hunt_id="h")
        assert repo.unwatch(listing["id"]) is True
        assert repo.list_watchlist(hunt_id="h") == []

    def test_unwatching_something_not_watched_is_false(self, repo: Repository) -> None:
        assert repo.unwatch(42) is False


class TestRules:
    def test_a_rule_version_is_written_and_read_back(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        version = repo.add_rule_version(
            hunt_id="h", content="version: 1\n", change_summary="the first", source="human"
        )
        assert version == 1
        stored = repo.get_rule_version(1)
        assert stored is not None
        assert stored["content"] == "version: 1\n"
        assert stored["source"] == "human"

    def test_the_versions_are_numbered_in_order(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        assert repo.add_rule_version(hunt_id="h", content="a") == 1
        assert repo.add_rule_version(hunt_id="h", content="b") == 2
        assert repo.add_rule_version(hunt_id="h", content="c") == 3

    def test_the_current_version_is_the_newest(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        repo.add_rule_version(hunt_id="h", content="a")
        repo.add_rule_version(hunt_id="h", content="b")
        assert repo.current_rule_version() == 2

    def test_a_pending_change_is_written_and_read_back(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        change = repo.add_pending_change(
            hunt_id="h",
            proposed_yaml="version: 2\n",
            diff_summary="+ include: monitors",
            affected_listings=3,
        )
        assert change["status"] == "pending"
        assert change["affected_listings"] == 3
        pending = repo.list_pending_changes(hunt_id="h", status="pending")
        assert len(pending) == 1

    def test_a_pending_change_can_be_applied(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        change = repo.add_pending_change(
            hunt_id="h", proposed_yaml="version: 2\n", diff_summary="s"
        )
        assert repo.apply_pending_change(change["id"]) is True
        assert repo.list_pending_changes(hunt_id="h", status="pending") == []
        applied = repo.list_pending_changes(hunt_id="h", status="applied")
        assert len(applied) == 1
        assert applied[0]["applied_at"] is not None

    def test_a_pending_change_can_be_discarded(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        change = repo.add_pending_change(
            hunt_id="h", proposed_yaml="version: 2\n", diff_summary="s"
        )
        assert repo.discard_pending_change(change["id"]) is True
        assert repo.list_pending_changes(hunt_id="h", status="pending") == []


class TestSourceHealth:
    def test_the_health_of_a_source_is_written_and_read_back(self, repo: Repository) -> None:
        repo.set_source_health("peoples", state="ok", message="all good")
        health = repo.get_source_health("peoples")
        assert health is not None
        assert health["state"] == "ok"
        assert health["message"] == "all good"

    def test_a_failure_counts_up(self, repo: Repository) -> None:
        repo.set_source_health("peoples", state="ok")
        repo.set_source_health("peoples", state="blocked", error=True)
        health = repo.get_source_health("peoples")
        assert health is not None
        assert health["state"] == "blocked"
        assert health["consecutive_failures"] == 1

    def test_a_success_resets_the_failure_count(self, repo: Repository) -> None:
        repo.set_source_health("peoples", state="blocked", error=True)
        repo.set_source_health("peoples", state="ok")
        health = repo.get_source_health("peoples")
        assert health is not None
        assert health["consecutive_failures"] == 0
        assert health["last_success_at"] is not None

    def test_the_health_of_every_source_is_listed(self, repo: Repository) -> None:
        repo.set_source_health("peoples", state="ok")
        repo.set_source_health("facebook", state="login_required")
        health = repo.list_source_health()
        assert {h["source_id"] for h in health} == {"peoples", "facebook"}


class TestRuns:
    def test_a_run_is_started_and_finished(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        run = repo.start_run(hunt_id="h", source_id="peoples", run_token="abc")
        assert run["status"] == "running"
        repo.finish_run(
            run["id"],
            status="ok",
            listings_seen=10,
            listings_new=2,
            ai_calls=1,
            tokens_in=500,
            tokens_out=50,
        )
        stored = repo.get_run(run["id"])
        assert stored is not None
        assert stored["status"] == "ok"
        assert stored["listings_seen"] == 10
        assert stored["listings_new"] == 2
        assert stored["tokens_in"] == 500
        assert stored["finished_at"] is not None

    def test_the_runs_are_listed_newest_first(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        first = repo.start_run(hunt_id="h", source_id="a", started_at=100.0)
        second = repo.start_run(hunt_id="h", source_id="b", started_at=200.0)
        runs = repo.list_runs(hunt_id="h")
        assert [r["id"] for r in runs] == [second["id"], first["id"]]

    def test_the_runs_of_a_source_are_listed(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        repo.start_run(hunt_id="h", source_id="a")
        repo.start_run(hunt_id="h", source_id="b")
        assert len(repo.list_runs(hunt_id="h", source_id="a")) == 1


class TestRetention:
    def test_old_listings_and_verdicts_are_removed(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        old = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="Old",
            content_hash="a",
            first_seen_at=0.0,
            last_seen_at=0.0,
        )
        assert old is not None
        repo.add_verdict(
            listing_id=old["id"], hunt_id="h", verdict="SKIP", rules_version=1, created_at=0.0
        )
        repo.add_user_action(listing_id=old["id"], hunt_id="h", action="skip", created_at=0.0)
        removed = repo.apply_retention(now=1000.0 * 24 * 3600)
        assert removed["listings"] == 1
        assert removed["verdicts"] == 1
        assert repo.get_listing(old["id"]) is None

    def test_the_user_actions_are_never_removed(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        old = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="Old",
            content_hash="a",
            first_seen_at=0.0,
            last_seen_at=0.0,
        )
        assert old is not None
        repo.add_user_action(listing_id=old["id"], hunt_id="h", action="skip", created_at=0.0)
        repo.apply_retention(now=1000.0 * 24 * 3600)
        actions = repo.list_user_actions(hunt_id="h")
        assert len(actions) == 1
        # the listing is gone, but the action keeps its place (its listing is NULL)
        assert actions[0]["listing_id"] is None

    def test_the_rule_versions_are_never_removed(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        repo.add_rule_version(hunt_id="h", content="a", created_at=0.0)
        repo.apply_retention(now=1000.0 * 24 * 3600)
        assert repo.get_rule_version(1) is not None

    def test_the_watchlist_of_a_removed_listing_goes_too(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        old = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="Old",
            content_hash="a",
            first_seen_at=0.0,
            last_seen_at=0.0,
        )
        assert old is not None
        repo.watch(old["id"], hunt_id="h")
        repo.apply_retention(now=1000.0 * 24 * 3600)
        assert repo.list_watchlist(hunt_id="h") == []

    def test_a_recent_listing_is_kept(self, repo: Repository) -> None:
        repo.add_hunt("h", "H")
        recent = repo.upsert_listing(
            source_id="s",
            source_listing_id="s:1",
            hunt_id="h",
            url="https://x/1",
            title="Recent",
            content_hash="a",
            first_seen_at=1000.0 * 24 * 3600 - 60,
            last_seen_at=1000.0 * 24 * 3600 - 60,
        )
        assert recent is not None
        removed = repo.apply_retention(now=1000.0 * 24 * 3600)
        assert removed["listings"] == 0
        assert repo.get_listing(recent["id"]) is not None

    def test_the_retention_periods_are_the_ones_the_plan_locks(self) -> None:
        assert LISTING_RETENTION_DAYS == 90
        assert USER_ACTION_RETENTION_DAYS is None  # never removed
