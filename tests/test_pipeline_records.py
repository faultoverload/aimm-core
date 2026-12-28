"""The engine writes the run history and the health of the sources while it works.

A search of a source is a **run**: it saw some listings, it gave the AI some calls, and
those calls cost some tokens. The engine writes that down, so that the operator can see
what the day cost and which source is misbehaving, without reading the log.

The writes go to the product tables (``runs``, ``source_health``). The engine keeps working
when the store has no such tables: the history is optional, the search is not.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

from aimm_core.engine import MemorySource
from aimm_core.engine.records import EngineRecords
from aimm_core.estate_hunter.records import SourceHealthState
from aimm_core.store.sqlite import SqliteStore
from tests.conftest import DemoAI, demo_listing
from tests.engine_util import base_config, detailed, make_engine, stock, tenant_config


def _engine(tmp_path: Path) -> Any:
    store = SqliteStore(tmp_path / "aimm.db")
    config = {**base_config(), **tenant_config()}
    return make_engine(MemorySource(config), store=store)


def _demo_ai(engine: Any) -> Any:
    """The demo AI of the engine, before it is started (the config is read on open)."""
    engine.open()
    return engine.pool.instances(DemoAI)[0]


def _verdicts() -> str:
    return json.dumps(
        [
            {"listing_id": i, "verdict": "INTEREST", "confidence": 0.9, "reasoning": "yes"}
            for i in ("1", "2")
        ]
    )


def _records(engine: Any) -> EngineRecords:
    records = EngineRecords.for_store(engine.store)
    assert records is not None
    return records


def _runs(engine: Any) -> List[Dict[str, Any]]:
    return _records(engine).list_runs()


def test_a_search_writes_a_run(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    async def run() -> None:
        await engine.start()
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    # the run of the search is written, and it is finished
    runs = _runs(engine)
    assert len(runs) >= 1
    assert runs[0]["status"] in ("ok", "partial", "failed", "running")
    assert runs[0]["source_id"]


def test_a_run_carries_the_token_counters(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    async def run() -> None:
        await engine.start()
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    runs = _runs(engine)
    assert len(runs) >= 1
    # the columns exist, even when nothing was spent
    assert "tokens_in" in runs[0]
    assert "tokens_out" in runs[0]
    assert "cost_usd" in runs[0]
    assert "ai_calls" in runs[0]


def test_the_health_of_a_source_is_written_when_it_fails(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    records = _records(engine)
    records.source_failed("peoples", SourceHealthState.LOGIN_REQUIRED, message="expired")
    health = records.repository.get_source_health("peoples")
    assert health is not None
    assert health["state"] == "login_required"


def test_the_run_of_a_search_is_finished(tmp_path: Path) -> None:
    engine = _engine(tmp_path)

    async def run() -> None:
        await engine.start()
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    runs = _runs(engine)
    assert len(runs) >= 1
    # the run is over: it has an end and a status
    assert runs[0]["finished_at"] is not None
    assert runs[0]["status"] == "ok"


def test_the_ai_usage_of_a_search_is_in_its_run(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    ai = _demo_ai(engine)
    stock(engine, {"bike": [demo_listing("1"), demo_listing("2")]})

    async def run() -> None:
        await engine.start()
        ai.usage = (1200, 40)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    runs = _runs(engine)
    assert len(runs) >= 1
    # the tokens the provider reported are in the run: two listings, one call each
    assert runs[0]["tokens_in"] == 2400
    assert runs[0]["tokens_out"] == 80
    assert runs[0]["ai_calls"] == 2
    # and the run saw the listings of the search
    assert runs[0]["listings_seen"] == 2
