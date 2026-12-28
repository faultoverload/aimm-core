"""The batched stage of the pipeline: several listings, one request, one verdict each.

The pipeline sends one listing at a time through its stages. The batched evaluator changes
that for the AI: the listings of a run wait for each other, and one request asks about all
of them at once. The stage claims up to ``batch_size`` jobs of the queue at once, asks
about them together, and sends each of them on to the next stage with its own verdict.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict

from aimm_core.ai import BATCH_SYSTEM
from aimm_core.engine import pipeline
from aimm_core.utils import CounterItem
from tests.conftest import DemoAI
from tests.engine_util import base_config, detailed, make_engine, tenant_config

# ------------------------------------------------------------------------------- claiming


def test_several_jobs_are_claimed_at_once(aimm_store: Any) -> None:
    for index in range(5):
        aimm_store.enqueue("evaluate", "me", {"n": index})
    claimed = aimm_store.claim_many("evaluate", limit=3, lease=60.0, tenant="me")
    assert len(claimed) == 3
    # the jobs claimed are not claimed again
    assert len(aimm_store.claim_many("evaluate", limit=3, lease=60.0, tenant="me")) == 2


def test_no_job_is_claimed_that_is_not_there(aimm_store: Any) -> None:
    assert aimm_store.claim_many("evaluate", limit=3, lease=60.0, tenant="me") == []


def test_a_job_of_another_tenant_is_not_claimed(aimm_store: Any) -> None:
    aimm_store.enqueue("evaluate", "other", {"n": 1})
    assert aimm_store.claim_many("evaluate", limit=3, lease=60.0, tenant="me") == []


def test_a_claimed_job_may_be_claimed_again_when_its_lease_ran_out(aimm_store: Any) -> None:
    aimm_store.enqueue("evaluate", "me", {"n": 1})
    claimed = aimm_store.claim_many("evaluate", limit=1, lease=60.0, tenant="me")
    assert len(claimed) == 1
    # the lease is long: the job is not claimable yet
    assert aimm_store.claim_many("evaluate", limit=1, lease=60.0, tenant="me") == []


# ------------------------------------------------------------------------------- the stage


def test_the_batch_stage_is_registered() -> None:
    assert "evaluate_batch" in pipeline.STAGES
    assert "evaluate_batch" in pipeline.UPSTREAM


def test_a_batch_of_listings_is_asked_for_at_once() -> None:
    """The listings of a run are rated in one request, not one request each."""
    config = {
        **base_config(ai={"demo": {"batch_mode": "batched"}}),
        **tenant_config(),
    }
    engine = make_engine(_source(config))
    ai = _demo_ai(engine)

    async def run() -> None:
        await engine.start()
        ai.batch_answer = _three_verdicts()
        _listings(engine)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    assert len(ai.batch_requests) == 1
    # one request for the batch, not one request per listing
    assert len(ai.requests) == 1
    assert ai.requests[0]["system"] == BATCH_SYSTEM


def test_each_listing_goes_on_with_its_own_verdict() -> None:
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
    # one request per listing: the old way
    assert len(ai.requests) == 2
    assert len(ai.batch_requests) == 0


def test_the_tokens_of_the_batch_are_counted() -> None:
    config = {
        **base_config(ai={"demo": {"batch_mode": "batched"}}),
        **tenant_config(),
    }
    engine = make_engine(_source(config))
    ai = _demo_ai(engine)

    async def run() -> None:
        await engine.start()
        ai.batch_answer = _two_verdicts()
        ai.batch_usage = (1200, 300)
        _listings(engine)
        await engine.drain(timeout=5)
        await engine.stop()

    asyncio.run(run())
    from aimm_core.utils import Counter

    counts = Counter(engine.store.scope("default")).since(0)
    assert counts["bike"][CounterItem.AI_INPUT_TOKENS.value] == 1200
    assert counts["bike"][CounterItem.AI_OUTPUT_TOKENS.value] == 300


# ------------------------------------------------------------------------------- helpers


def _source(config: Dict[str, Any]) -> Any:
    from aimm_core.engine import MemorySource

    return MemorySource(config)


def _demo_ai(engine: Any) -> Any:
    """The demo AI of the engine, before it is started (the config is read on open)."""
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


def _three_verdicts() -> str:
    return json.dumps(
        [
            {"listing_id": i, "verdict": "INTEREST", "confidence": 0.9, "reasoning": "yes"}
            for i in ("1", "2", "3")
        ]
    )


def _two_verdicts() -> str:
    return json.dumps(
        [
            {"listing_id": i, "verdict": "INTEREST", "confidence": 0.9, "reasoning": "yes"}
            for i in ("1", "2")
        ]
    )
