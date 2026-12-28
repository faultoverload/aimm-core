"""The engine writes the health of a source, when the source misbehaves.

The card asks for a ``source_health`` table **written by the engine**: the states are
``ok``, ``degraded``, ``login_required``, ``markup_changed``, ``blocked``, ``disabled``
and ``unknown``. A collector says which of these it is in by raising an error that names
its state (the collectors' ``CollectorError.state``); anything else is a bug, and a bug
is a ``degraded`` source, not a broken search.

A source that works is ``ok``. A source that never ran is ``unknown``.

The write is best effort: a source that cannot be written about never breaks a search.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

from aimm_core.engine import MemorySource
from aimm_core.engine.records import EngineRecords
from aimm_core.estate_hunter.records import SourceHealthState
from aimm_core.store.sqlite import SqliteStore
from tests.engine_util import base_config, make_engine, tenant_config


class CollectorError(Exception):
    """An error of a collector, naming the health state it means."""

    state = "error"


class LoginRequiredError(CollectorError):
    state = "login_required"


class MarkupChangedError(CollectorError):
    state = "markup_changed"


def _engine(tmp_path: Path, error: Optional[Exception] = None) -> Any:
    store = SqliteStore(tmp_path / "aimm.db")
    config = {**base_config(), **tenant_config()}
    engine = make_engine(MemorySource(config), store=store)
    engine.open()
    marketplace = engine.pool.instances(_marketplace_class())[0]
    if error is not None:
        marketplace.search_error = error  # type: ignore[attr-defined]
    return engine


def _marketplace_class() -> Any:
    from aimm_core.testing import DemoMarketplace

    return DemoMarketplace


def _records(engine: Any) -> EngineRecords:
    records = EngineRecords.for_store(engine.store)
    assert records is not None
    return records


def _health(engine: Any) -> List[Dict[str, Any]]:
    return _records(engine).repository.list_source_health()


class TestTheEngineWritesTheHealthOfASource:
    def test_a_source_that_works_is_ok(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path)

        async def run() -> None:
            await engine.start()
            await engine.drain(timeout=5)
            await engine.stop()

        asyncio.run(run())
        health = _health(engine)
        assert health, "the search wrote the health of its source"
        assert health[0]["state"] == SourceHealthState.OK

    def test_a_source_that_fails_says_why(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path, LoginRequiredError("the session expired"))

        async def run() -> None:
            await engine.start()
            await engine.drain(timeout=5)
            await engine.stop()

        asyncio.run(run())
        health = _health(engine)
        assert health, "the failed search wrote the health of its source"
        assert health[0]["state"] == "login_required"

    def test_a_source_whose_markup_changed_says_so(self, tmp_path: Path) -> None:
        engine = _engine(tmp_path, MarkupChangedError("the page is not what it was"))

        async def run() -> None:
            await engine.start()
            await engine.drain(timeout=5)
            await engine.stop()

        asyncio.run(run())
        health = _health(engine)
        assert health[0]["state"] == "markup_changed"

    def test_a_bug_leaves_the_source_degraded(self, tmp_path: Path) -> None:
        # an error that names no state is a bug: the source is degraded, not broken
        engine = _engine(tmp_path, ValueError("a bug"))

        async def run() -> None:
            await engine.start()
            await engine.drain(timeout=5)
            await engine.stop()

        asyncio.run(run())
        health = _health(engine)
        assert health[0]["state"] == SourceHealthState.DEGRADED
