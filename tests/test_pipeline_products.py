"""The engine writes what it finds into the product tables, not only into aimm's cache.

The bug this guards against (seen live on 2026-12-28): the engine collected listings (the
``cache`` and ``queue`` tables filled up) and wrote ``runs`` and ``source_health``, but the
product table ``listings`` stayed empty, so the API and the viewer showed nothing.

Every test here runs a whole engine over a fake marketplace and reads the product tables
back through the repository (and, for the last ones, through the HTTP API).
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, Iterable

import pytest

from aimm_core.api.app import create_app
from aimm_core.engine import MemorySource
from aimm_core.engine.records import EngineRecords
from aimm_core.listing import Listing
from aimm_core.store.sqlite import SqliteStore
from tests.engine_util import base_config, make_engine, run, stock, tenant_config
from tests.estate_hunter.api_client import Client

TOKEN = "service-token-for-the-tests"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """The AI never downloads a photo in these tests."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("no network in tests")

    monkeypatch.setattr("aimm_core.ai.fetch_listing_image", refuse)


def _engine(tmp_path: Path, **item: Any) -> Any:
    store = SqliteStore(tmp_path / "aimm.db")
    config = {**base_config(), **tenant_config(**item)}
    return make_engine(MemorySource(config), store=store, search_reuse=0)


def _repo(engine: Any) -> Any:
    records = EngineRecords.for_store(engine.store)
    assert records is not None
    return records.repository


def _auction(listing_id: str, title: str, **values: Any) -> Any:
    """A listing the way an auction collector gives it: the facts of the lot are in extras."""
    from aimm_core.testing import demo_listing

    extras = {
        "price_value": 125.0,
        "price_currency": "USD",
        "bid_count": 3,
        "end_time": time.time() + 7200,
        "auction_name": "Estate of A. Person",
        "agency": "Peoples",
        "pickup_address": "1 Main St, Fairfax VA",
        "location_text": "Fairfax, VA",
        "distance_miles": 12.5,
        "lot_id": f"A1-{listing_id}",
        "lot_number": listing_id,
    }
    extras.update(values.pop("extras", {}))
    values.setdefault("price", "$125.00")
    values.setdefault("images", [f"https://example.invalid/{listing_id}-1.jpg"])
    values.setdefault("image", f"https://example.invalid/{listing_id}-1.jpg")
    return demo_listing(listing_id, title, extras=extras, **values)


async def _search(engine: Any, results: Dict[str, Iterable[Listing]]) -> None:
    engine.open()
    stock(engine, results)
    await run(engine)


async def test_every_listing_the_engine_sees_is_a_product_listing(tmp_path: Path) -> None:
    engine = _engine(tmp_path, antikeywords="broken")
    await _search(
        engine,
        {
            "bike": [
                _auction("1", "Trek road bike"),
                _auction("2", "Road bike, broken frame"),
                _auction("3", "Gravel bike"),
            ]
        },
    )
    repo = _repo(engine)
    rows = {row["source_listing_id"]: row for row in repo.list_listings()}
    # one row per listing seen, including the one the prefilter dropped
    assert sorted(rows) == ["demo:1", "demo:2", "demo:3"]
    row = rows["demo:1"]
    assert row["source_id"] == "demo"
    assert row["title"] == "Trek road bike"
    assert row["price"] == 125.0
    assert row["currency"] == "USD"
    assert row["bid_count"] == 3
    assert row["end_time"] and row["end_time"] > time.time()
    assert row["distance_miles"] == 12.5
    assert row["pickup_address"] == "1 Main St, Fairfax VA"
    assert row["auction_name"] == "Estate of A. Person"
    assert row["agency"] == "Peoples"
    assert row["lot_id"] == "A1-1"
    assert json.loads(row["images"]) == ["https://example.invalid/1-1.jpg"]
    assert row["url"].startswith("http")
    assert row["status"] == "active"
    assert row["first_seen_at"] and row["last_seen_at"]
    # the page of the listing was read: its description and seller are in the row
    assert row["description"] == "Good condition."
    assert row["seller"] == "Seller 1"
    # what the source sent that has no column of its own is kept
    assert json.loads(row["raw"])["lot_number"] == "1"


async def test_every_decision_is_a_verdict(tmp_path: Path) -> None:
    engine = _engine(tmp_path, antikeywords="broken")
    await _search(
        engine,
        {"bike": [_auction("1", "Trek road bike"), _auction("2", "Road bike, broken frame")]},
    )
    repo = _repo(engine)
    by_listing = {
        row["source_listing_id"]: repo.latest_verdict(row["id"]) for row in repo.list_listings()
    }
    # the one the AI rated has its rating; the prefiltered one is stored as EXCLUDED, with why
    assert by_listing["demo:1"] is not None
    assert by_listing["demo:1"]["verdict"] in ("INTEREST", "MAYBE", "SKIP")
    assert by_listing["demo:2"] is not None
    assert by_listing["demo:2"]["verdict"] == "EXCLUDED"
    assert "broken" in by_listing["demo:2"]["reasoning"]


async def test_a_second_pass_updates_and_never_duplicates(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    await _search(engine, {"bike": [_auction("1", "Trek road bike"), _auction("2", "Gravel")]})
    repo = _repo(engine)
    first = {row["source_listing_id"]: row for row in repo.list_listings()}
    verdicts_before = len(repo.list_verdicts())

    time.sleep(0.01)
    # the same lots, one more bid
    stock(
        engine,
        {
            "bike": [
                _auction("1", "Trek road bike", extras={"bid_count": 4, "price_value": 150.0}),
                _auction("2", "Gravel"),
            ]
        },
    )
    for scheduled in engine.tenants.values():
        engine.search_now(scheduled.name)
    await run(engine)

    second = {row["source_listing_id"]: row for row in repo.list_listings()}
    assert sorted(second) == sorted(first)
    assert second["demo:1"]["id"] == first["demo:1"]["id"]
    assert second["demo:1"]["last_seen_at"] >= first["demo:1"]["last_seen_at"]
    assert second["demo:1"]["first_seen_at"] == first["demo:1"]["first_seen_at"]
    assert second["demo:1"]["bid_count"] == 4
    assert second["demo:1"]["price"] == 150.0
    assert len(repo.list_verdicts()) == verdicts_before
    # the second pass was every listing seen before: no later stage ran, and its run still
    # ended
    runs = repo.list_runs()
    assert len(runs) == 2
    assert {run["status"] for run in runs} == {"ok"}
    assert all(run["listings_seen"] == 2 for run in runs)


async def test_a_run_ends_with_what_it_saw(tmp_path: Path) -> None:
    engine = _engine(tmp_path, antikeywords="broken")
    await _search(
        engine,
        {
            "bike": [
                _auction("1", "Trek road bike"),
                _auction("2", "Road bike, broken frame"),
                _auction("3", "Gravel"),
            ]
        },
    )
    runs = EngineRecords.for_store(engine.store).list_runs()  # type: ignore[union-attr]
    assert len(runs) == 1
    [one] = runs
    assert one["status"] == "ok"
    assert one["finished_at"] is not None
    assert one["listings_seen"] == 3
    assert one["listings_new"] == 3
    assert one["listings_filtered"] == 1


async def test_a_listing_dropped_before_the_ai_still_ends_the_run(tmp_path: Path) -> None:
    """Every listing excluded: no job reaches ``decide``, yet the run must not stay open."""
    engine = _engine(tmp_path, antikeywords="broken")
    await _search(engine, {"bike": [_auction("2", "Road bike, broken frame")]})
    [one] = EngineRecords.for_store(engine.store).list_runs()  # type: ignore[union-attr]
    assert one["status"] == "ok"
    assert one["listings_filtered"] == 1


async def test_a_run_left_running_by_a_dead_process_is_closed_at_startup(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "aimm.db")
    repo = EngineRecords.for_store(store).repository  # type: ignore[union-attr]
    stuck = repo.start_run(source_id="demo", hunt_id=None, search_id="s", run_token="gone")
    engine = make_engine(MemorySource({**base_config(), **tenant_config()}), store=store)
    engine.open()
    closed = repo.get_run(stuck["id"])
    assert closed is not None
    assert closed["status"] == "interrupted"
    assert closed["finished_at"] is not None


async def test_a_run_with_work_still_queued_is_not_closed_at_startup(tmp_path: Path) -> None:
    store = SqliteStore(tmp_path / "aimm.db")
    repo = EngineRecords.for_store(store).repository  # type: ignore[union-attr]
    live = repo.start_run(source_id="demo", hunt_id="default", search_id="s", run_token="tok")
    engine = make_engine(MemorySource({**base_config(), **tenant_config()}), store=store)
    store.enqueue("quick", "default", {"x": 1}, run="tok")
    engine.open()
    still = repo.get_run(live["id"])
    assert still is not None
    assert still["status"] == "running"


# --- through the API -------------------------------------------------------------------------


async def test_the_api_serves_what_the_engine_collected(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    await _search(engine, {"bike": [_auction("1", "Trek road bike"), _auction("2", "Gravel")]})
    token = tmp_path / "token"
    token.write_text(TOKEN, encoding="utf-8")
    token.chmod(0o600)
    app = create_app(db_path=str(tmp_path / "aimm.db"), token_path=str(token))
    client = Client(app)
    answer = client.get("/api/v1/listings", headers={"Authorization": f"Bearer {TOKEN}"})
    assert answer.status_code == 200
    body = answer.get_json()
    assert body["total"] == 2
    item = next(i for i in body["items"] if i["id"] == "demo:1")
    assert item["title"] == "Trek road bike"
    assert item["price_value"] == 125.0
    assert item["images"] == ["https://example.invalid/1-1.jpg"]
    assert item["description"] == "Good condition."
    assert item["end_time"] is not None and item["ends_in"]
    assert item["bid_count"] == 3
    assert item["extras"]["lot_number"] == "1"
    assert item["verdict"] is not None


def test_asyncio_marker_is_not_needed() -> None:
    # the module's tests are async; pytest-asyncio runs them in auto mode (see pyproject)
    assert asyncio.iscoroutinefunction(_search)
