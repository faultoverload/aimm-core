"""The run records and the source health: what the engine writes while it works.

The DDL of the ``runs`` and ``source_health`` tables belongs to the product schema
(``aimm_core.estate_hunter.schema.sql``, applied by the migrations). This module is the
engine's way of writing them: a run is started, filled with what the run saw and what it
cost, and finished; a source's health is written when the source misbehaves.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.records import (
    RunRecorder,
    SourceHealthState,
    SourceHealthWriter,
)
from aimm_core.estate_hunter.repository import Repository
from aimm_core.utils import RunCounters


@pytest.fixture
def repo(tmp_path: Path) -> Repository:
    conn = sqlite3.connect(tmp_path / "eh.db")
    conn.row_factory = sqlite3.Row
    apply_migrations(conn)
    return Repository(conn)


class TestSourceHealthState:
    def test_the_states_of_the_plan_are_known(self) -> None:
        # the card locks these seven
        for name in (
            "ok",
            "degraded",
            "login_required",
            "markup_changed",
            "blocked",
            "disabled",
            "unknown",
        ):
            assert name in SourceHealthState.values()

    def test_the_states_the_schema_card_added_are_known(self) -> None:
        # the schema card (PR #5) named two more
        assert "rate_limited" in SourceHealthState.values()
        assert "network_error" in SourceHealthState.values()

    def test_the_states_are_the_ones_the_card_locks(self) -> None:
        # no state outside the two lists may appear
        expected = {
            "ok",
            "degraded",
            "login_required",
            "markup_changed",
            "blocked",
            "disabled",
            "unknown",
            "rate_limited",
            "network_error",
        }
        assert set(SourceHealthState.values()) == expected

    def test_a_state_of_a_run_may_be_checked(self) -> None:
        assert SourceHealthState.is_valid("degraded")
        assert not SourceHealthState.is_valid("broken")


class TestSourceHealthWriter:
    def test_a_healthy_source_is_written(self, repo: Repository) -> None:
        writer = SourceHealthWriter(repo)
        writer.ok("peoples", message="all good")
        health = repo.get_source_health("peoples")
        assert health is not None
        assert health["state"] == "ok"
        assert health["message"] == "all good"
        assert health["consecutive_failures"] == 0

    def test_a_failing_source_counts_up(self, repo: Repository) -> None:
        writer = SourceHealthWriter(repo)
        writer.fail("peoples", SourceHealthState.LOGIN_REQUIRED, message="login expired")
        writer.fail("peoples", SourceHealthState.LOGIN_REQUIRED, message="login expired")
        health = repo.get_source_health("peoples")
        assert health is not None
        assert health["state"] == "login_required"
        assert health["consecutive_failures"] == 2

    def test_a_source_that_works_again_is_reset(self, repo: Repository) -> None:
        writer = SourceHealthWriter(repo)
        writer.fail("peoples", SourceHealthState.BLOCKED)
        writer.ok("peoples")
        health = repo.get_source_health("peoples")
        assert health is not None
        assert health["state"] == "ok"
        assert health["consecutive_failures"] == 0
        assert health["last_success_at"] is not None

    def test_a_source_that_is_switched_off_is_marked_disabled(self, repo: Repository) -> None:
        writer = SourceHealthWriter(repo)
        writer.disabled("facebook", message="shipped disabled")
        health = repo.get_source_health("facebook")
        assert health is not None
        assert health["state"] == "disabled"

    def test_a_source_that_was_never_run_is_unknown(self, repo: Repository) -> None:
        writer = SourceHealthWriter(repo)
        writer.unknown("reddit")
        health = repo.get_source_health("reddit")
        assert health is not None
        assert health["state"] == "unknown"

    def test_the_health_of_every_source_is_listed(self, repo: Repository) -> None:
        writer = SourceHealthWriter(repo)
        writer.ok("peoples")
        writer.disabled("facebook")
        states = {row["source_id"]: row["state"] for row in writer.all()}
        assert states == {"peoples": "ok", "facebook": "disabled"}


class TestRunRecorder:
    def test_a_run_is_started_and_finished(self, repo: Repository) -> None:
        recorder = RunRecorder(repo)
        run = recorder.start(source_id="peoples", hunt_id="estate-sale", run_token="tok-1")
        assert run["status"] == "running"
        counters = RunCounters()
        counters.add_listings(seen=10, new=3, filtered=7)
        counters.add_usage(1200, 40)
        counters.add_cost(0.01)
        finished = recorder.finish(run["id"], counters, status="ok")
        assert finished is not None
        assert finished["status"] == "ok"
        assert finished["listings_seen"] == 10
        assert finished["listings_new"] == 3
        assert finished["listings_filtered"] == 7
        assert finished["tokens_in"] == 1200
        assert finished["tokens_out"] == 40
        assert finished["cost_usd"] == pytest.approx(0.01)
        assert finished["ai_calls"] == 1
        assert finished["finished_at"] is not None

    def test_a_failed_run_keeps_what_went_wrong(self, repo: Repository) -> None:
        recorder = RunRecorder(repo)
        run = recorder.start(source_id="peoples", run_token="tok-2")
        finished = recorder.finish(
            run["id"],
            RunCounters(),
            status="failed",
            error_kind="login_required",
            error_detail="the session expired",
        )
        assert finished is not None
        assert finished["status"] == "failed"
        assert finished["error_kind"] == "login_required"
        assert finished["error_detail"] == "the session expired"

    def test_the_runs_are_listed_newest_first(self, repo: Repository) -> None:
        recorder = RunRecorder(repo)
        first = recorder.start(source_id="peoples", run_token="a", started_at=100.0)
        second = recorder.start(source_id="peoples", run_token="b", started_at=200.0)
        recorder.finish(first["id"], RunCounters())
        recorder.finish(second["id"], RunCounters())
        runs = recorder.list(source_id="peoples")
        assert [run["run_token"] for run in runs] == ["b", "a"]

    def test_the_runs_of_a_source_are_kept_apart(self, repo: Repository) -> None:
        recorder = RunRecorder(repo)
        recorder.start(source_id="peoples", run_token="p")
        recorder.start(source_id="reddit", run_token="r")
        assert len(recorder.list(source_id="peoples")) == 1
        assert len(recorder.list(source_id="reddit")) == 1
        assert len(recorder.list()) == 2

    def test_the_ai_usage_of_a_run_is_counted(self, repo: Repository) -> None:
        recorder = RunRecorder(repo)
        run = recorder.start(source_id="peoples", run_token="tok-3")
        recorder.add_usage(run["id"], 500, 20)
        recorder.add_usage(run["id"], 300, 10)
        finished = recorder.finish(run["id"], RunCounters())
        assert finished is not None
        assert finished["tokens_in"] == 800
        assert finished["tokens_out"] == 30
        assert finished["ai_calls"] == 2

    def test_the_ai_usage_of_a_run_is_counted_even_before_it_finishes(
        self, repo: Repository
    ) -> None:
        recorder = RunRecorder(repo)
        run = recorder.start(source_id="peoples", run_token="tok-4")
        recorder.add_usage(run["id"], 500, 20)
        stored = repo.get_run(run["id"])
        assert stored is not None
        assert stored["tokens_in"] == 500
        assert stored["ai_calls"] == 1
