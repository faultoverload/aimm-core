"""The batched evaluator is on the way of every listing.

The card asks for a **new pipeline stage** that collects up to N listings per hunt into
one LLM request. That means the stage is not optional extra: the listings go through it.
What it does inside is up to the config: with ``batch_mode = "batched"`` the listings of
a run are rated in one request, with ``batch_mode = "per_listing"`` (the default) they are
rated one by one, which is what aimm always did.

A listing the model did not answer for is asked for again, on its own, so that no listing
is lost.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict

from aimm_core.ai import BATCH_SYSTEM
from aimm_core.engine import pipeline
from tests.conftest import DemoAI
from tests.engine_util import base_config, detailed, make_engine, tenant_config


def _source(config: Dict[str, Any]) -> Any:
    from aimm_core.engine import MemorySource

    return MemorySource(config)


def _demo_ai(engine: Any) -> Any:
    engine.open()
    return engine.pool.instances(DemoAI)[0]


def _listings(engine: Any) -> None:
    """Two listings waiting to be rated."""
    tenant = engine.tenants["default"]
    for index in (1, 2):
        listing = detailed(str(index), title=f"Bike {index}")
        engine.enqueue(
            "evaluate_batch",
            tenant,
            {"item": "bike", "marketplace": "demo", "listing": listing.__dict__},
        )


def _two_verdicts() -> str:
    return json.dumps(
        [
            {"listing_id": i, "verdict": "INTEREST", "confidence": 0.9, "reasoning": "yes"}
            for i in ("1", "2")
        ]
    )


def test_the_listings_go_through_the_batched_stage() -> None:
    """The stage before the AI sends the listings to the batched stage."""
    assert "evaluate_batch" in pipeline.STAGES
    assert "evaluate_batch" in pipeline.UPSTREAM
    # the ordinary stage is still there, for a listing that is asked for on its own
    assert "evaluate" in pipeline.STAGES


def test_a_batch_of_listings_is_asked_for_at_once() -> None:
    config = {
        **base_config(ai={"demo": {"batch_mode": "batched"}}),
        **tenant_config(),
    }
    engine = make_engine(_source(config))
    ai = _demo_ai(engine)

    async def run() -> None:
        await engine.start()
        ai.batch_answer = _two_verdicts()
        _listings(engine)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    assert len(ai.batch_requests) == 1
    assert len(ai.requests) == 1
    assert ai.requests[0]["system"] == BATCH_SYSTEM


def test_the_listings_are_rated_one_by_one_when_batching_is_off() -> None:
    config = {**base_config(), **tenant_config()}
    engine = make_engine(_source(config))
    ai = _demo_ai(engine)

    async def run() -> None:
        await engine.start()
        _listings(engine)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    # no batched request was made
    assert ai.batch_requests == []
    # each listing was rated on its own
    assert len(ai.requests) == 2


def test_each_listing_of_a_batch_goes_on_with_its_own_verdict() -> None:
    config = {
        **base_config(ai={"demo": {"batch_mode": "batched"}}),
        **tenant_config(),
    }
    engine = make_engine(_source(config))
    ai = _demo_ai(engine)

    async def run() -> None:
        await engine.start()
        ai.batch_answer = _two_verdicts()
        _listings(engine)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    ratings = engine.store.evaluation_query("default")
    assert len(ratings) == 2


def test_a_listing_the_model_skipped_is_not_lost() -> None:
    config = {
        **base_config(ai={"demo": {"batch_mode": "batched"}}),
        **tenant_config(),
    }
    engine = make_engine(_source(config))
    ai = _demo_ai(engine)

    async def run() -> None:
        await engine.start()
        # the model answered for the first listing only
        ai.batch_answer = json.dumps(
            [
                {
                    "listing_id": "1",
                    "verdict": "INTEREST",
                    "confidence": 0.9,
                    "reasoning": "yes",
                }
            ]
        )
        _listings(engine)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    # both listings are decided: the second one was asked for again, on its own
    ratings = engine.store.evaluation_query("default")
    assert len(ratings) == 2
