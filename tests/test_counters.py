"""The token and cost counters: what the AI spent, per item and per run.

A plain aimm counts how many searches it made and how many listings it looked at, but not
what the AI cost it. The counters here add that: the tokens the provider reported, and the
money they are worth. They are counters like the others, so the digest and any report can
read them the same way.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.records import RunRecorder
from aimm_core.estate_hunter.repository import Repository
from aimm_core.store import StoreScope
from aimm_core.utils import (
    Counter,
    CounterItem,
    RunCounters,
)


def test_the_token_counters_exist() -> None:
    assert CounterItem.AI_INPUT_TOKENS.value == "AI input tokens"
    assert CounterItem.AI_OUTPUT_TOKENS.value == "AI output tokens"
    assert CounterItem.AI_COST_USD.value == "AI cost USD"


def test_tokens_are_counted(tenant_store: StoreScope) -> None:
    counter = Counter(tenant_store)
    counter.increment(CounterItem.AI_INPUT_TOKENS, "bike", 1200)
    counter.increment(CounterItem.AI_OUTPUT_TOKENS, "bike", 300)
    counts = counter.since(0)
    assert counts["bike"][CounterItem.AI_INPUT_TOKENS.value] == 1200
    assert counts["bike"][CounterItem.AI_OUTPUT_TOKENS.value] == 300


def test_the_cost_is_counted_as_a_float(tenant_store: StoreScope) -> None:
    counter = Counter(tenant_store)
    counter.add_cost(CounterItem.AI_COST_USD, "bike", 0.0125)
    assert counter.cost(CounterItem.AI_COST_USD, "bike") == pytest.approx(0.0125)


def test_the_cost_of_a_window_is_read_in_dollars(tenant_store: StoreScope) -> None:
    counter = Counter(tenant_store)
    counter.add_cost(CounterItem.AI_COST_USD, "bike", 0.0125)
    assert counter.cost_since(CounterItem.AI_COST_USD, 0) == pytest.approx(0.0125)


def test_a_cost_of_several_calls_adds_up(tenant_store: StoreScope) -> None:
    counter = Counter(tenant_store)
    counter.add_cost(CounterItem.AI_COST_USD, "bike", 0.01)
    counter.add_cost(CounterItem.AI_COST_USD, "bike", 0.02)
    assert counter.cost(CounterItem.AI_COST_USD, "bike") == pytest.approx(0.03)


# ------------------------------------------------------------------------------- per run


def test_a_run_counts_what_it_spent(tenant_store: StoreScope) -> None:
    run = RunCounters()
    run.add_usage(1200, 300)
    run.add_cost(0.0125)
    assert run.tokens_in == 1200
    assert run.tokens_out == 300
    assert run.ai_calls == 1
    assert run.cost_usd == pytest.approx(0.0125)


def test_a_run_counts_several_calls(tenant_store: StoreScope) -> None:
    run = RunCounters()
    run.add_usage(100, 10)
    run.add_usage(200, 20)
    assert run.tokens_in == 300
    assert run.tokens_out == 30
    assert run.ai_calls == 2


def test_a_run_counts_the_listings_it_saw(tenant_store: StoreScope) -> None:
    run = RunCounters()
    run.add_listings(seen=5, new=2, filtered=1)
    assert run.listings_seen == 5
    assert run.listings_new == 2
    assert run.listings_filtered == 1


def test_a_run_with_nothing_is_empty() -> None:
    run = RunCounters()
    assert run.tokens_in == 0
    assert run.tokens_out == 0
    assert run.ai_calls == 0
    assert run.cost_usd == 0.0
    assert run.listings_seen == 0


def test_a_run_is_written_to_the_product_table(tmp_path: Path) -> None:
    # the run history lives in the product schema's `runs` table, not in aimm's own tables
    conn = sqlite3.connect(tmp_path / "eh.db")
    conn.row_factory = sqlite3.Row
    apply_migrations(conn)
    recorder = RunRecorder(Repository(conn))
    run = RunCounters()
    run.add_usage(1200, 300)
    run.add_cost(0.0125)
    run.add_listings(seen=5, new=2, filtered=1)
    started = recorder.start(source_id="peoples", run_token="run-1")
    saved = recorder.finish(started["id"], run)
    assert saved is not None
    assert saved["tokens_in"] == 1200
    assert saved["tokens_out"] == 300
    assert saved["ai_calls"] == 1
    assert saved["cost_usd"] == pytest.approx(0.0125)
    assert saved["listings_seen"] == 5


def test_the_runs_of_a_source_are_listed(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "eh.db")
    conn.row_factory = sqlite3.Row
    apply_migrations(conn)
    recorder = RunRecorder(Repository(conn))
    for name in ("run-1", "run-2"):
        started = recorder.start(source_id="peoples", run_token=name)
        recorder.finish(started["id"], RunCounters())
    runs = recorder.list(source_id="peoples")
    assert sorted(r["run_token"] for r in runs) == ["run-1", "run-2"]


def test_a_run_that_is_not_there_is_none(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "eh.db")
    conn.row_factory = sqlite3.Row
    apply_migrations(conn)
    recorder = RunRecorder(Repository(conn))
    assert recorder.get(1234) is None
