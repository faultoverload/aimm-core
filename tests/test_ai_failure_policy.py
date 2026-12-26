"""What happens when no AI service answers: the failure policy of an item.

The policy says what aimm does with a listing it could not rate:

- ``notify_all``: the listing is notified (aimm's long-standing behaviour: a listing that
  could not be rated is a good deal);
- ``notify_none``: the listing is not notified, and recorded as pending;
- ``queue``: the listing is held and rated again later.
"""

from __future__ import annotations

from typing import Any

import pytest

from aimm_core.evaluations import NOTIFIED, PENDING, iter_evaluations
from aimm_core.testing import DemoAI, DemoChannel, DemoMarketplace, demo_listing
from tests.engine_util import base_config, run, single, stock, tenant_config


def records(engine: Any, tenant: str = "default") -> dict:
    return {r.id: r for r in iter_evaluations(engine.store.scope(tenant))}


def marketplace(engine: Any) -> DemoMarketplace:
    [found] = engine.instances(DemoMarketplace)
    return found


def broken_config(**item: Any) -> dict:
    """A config whose AI service fails at once (one try, so the tests are quick)."""
    return {
        **base_config(ai={"demo": {"max_retries": 1}}),
        **tenant_config(**item),
    }


def break_the_ai(engine: Any) -> DemoAI:
    """Make the AI service of the engine fail, whatever it is asked.

    Returns the service, whose ``attempts`` count the questions it was asked.
    """
    ai = engine.instances(DemoAI)[0]
    ai.attempts = 0

    def fail(*args: Any, **kwargs: Any) -> str:
        ai.attempts += 1
        raise RuntimeError("the model is down")

    ai.complete = fail  # type: ignore[method-assign]
    # aimm waits 5 seconds before it tries again; the tests do not
    ai.retry_delay = lambda error: 0.0  # type: ignore[method-assign]
    return ai


async def test_without_a_policy_every_listing_is_notified() -> None:
    """The default keeps aimm's behaviour: a listing that could not be rated is notified."""
    engine = single(broken_config())
    engine.open()
    stock(engine, {"bike": [demo_listing("1", "Trek road bike")]})
    break_the_ai(engine)
    await run(engine)
    assert [title for _, title, _ in DemoChannel.sent] == ["Found 1 new bike from demo"]
    assert records(engine)["1"].stage == NOTIFIED
    await engine.stop()


async def test_notify_none_keeps_the_listing_from_the_user() -> None:
    """With notify_none, an AI outage notifies nothing; the listing waits as pending."""
    engine = single(broken_config(ai_failure_policy="notify_none"))
    engine.open()
    stock(engine, {"bike": [demo_listing("1", "Trek road bike")]})
    break_the_ai(engine)
    await run(engine)
    assert DemoChannel.sent == []
    record = records(engine)["1"]
    assert record.stage != NOTIFIED
    assert record.state == PENDING
    await engine.stop()


async def test_queue_holds_the_listing_until_the_model_answers() -> None:
    """With queue, the listing is rated again later instead of being notified or dropped."""
    engine = single(broken_config(ai_failure_policy="queue"), ai_failure_retry_delay=0)
    engine.open()
    stock(engine, {"bike": [demo_listing("1", "Trek road bike")]})
    ai = engine.instances(DemoAI)[0]
    # the first question fails, the next one is answered
    ai.answers = [RuntimeError("the model is down")]
    # aimm waits 5 seconds before it tries again; the tests do not
    ai.retry_delay = lambda error: 0.0  # type: ignore[method-assign]
    await run(engine)
    # the listing was held while the model was down, and notified once it answered
    assert len(ai.requests) >= 2
    assert [title for _, title, _ in DemoChannel.sent] == ["Found 1 new bike from demo"]
    assert records(engine)["1"].stage == NOTIFIED
    await engine.stop()


async def test_the_policy_of_the_marketplace_is_used_when_the_item_has_none() -> None:
    """The policy is a common option: the marketplace's value is the item's fallback."""
    engine = single(
        {
            **base_config(
                ai={"demo": {"max_retries": 0}},
                marketplace={
                    "demo": {"search_city": "houston", "ai_failure_policy": "notify_none"}
                },
            ),
            **tenant_config(),
        }
    )
    engine.open()
    stock(engine, {"bike": [demo_listing("1", "Trek road bike")]})
    break_the_ai(engine)
    await run(engine)
    assert DemoChannel.sent == []
    await engine.stop()


def test_an_unknown_policy_is_rejected() -> None:
    from aimm_core.marketplaces.base import ItemConfig

    with pytest.raises(ValueError, match="ai_failure_policy"):
        ItemConfig(name="bike", search_phrases="bike", ai_failure_policy="notify_everything")


def test_the_known_policies_are_accepted() -> None:
    from aimm_core.marketplaces.base import ItemConfig

    for policy in ("notify_all", "notify_none", "queue"):
        config = ItemConfig(name="bike", search_phrases="bike", ai_failure_policy=policy)
        assert config.ai_failure_policy == policy
