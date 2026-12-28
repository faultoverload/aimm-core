"""The batched evaluator: one request for several listings, and the fallback to one by one.

A backend that does not know about batches keeps working: the default ``evaluate_batch``
asks about one listing at a time, exactly as ``evaluate`` does. A backend that does know
about batches overrides it and answers for the whole batch in one request.

The answer is read forgivingly: a listing the model did not answer for is asked for again,
on its own, so that no listing is lost.
"""

from __future__ import annotations

import json
from typing import Any, List

import pytest

from aimm_core.ai import AIBackend, AIConfig
from aimm_core.listing import Listing
from aimm_core.utils import Counter, CounterItem
from tests.conftest import DemoAI, DemoAIConfig, DemoItemConfig, DemoMarketplaceConfig


@pytest.fixture
def listings() -> List[Listing]:
    return [
        Listing(
            marketplace="demo",
            name="bike",
            id=str(index),
            title=f"Bike {index}",
            image="",
            price=f"${100 + index}",
            post_url=f"https://demo.example/item/{index}",
            location="Houston, TX",
            seller="Alice",
            condition="used",
            description="A good bike.",
        )
        for index in range(1, 4)
    ]


@pytest.fixture
def item_config() -> DemoItemConfig:
    return DemoItemConfig(name="bike", search_phrases=["road bike"])


@pytest.fixture
def marketplace_config() -> DemoMarketplaceConfig:
    return DemoMarketplaceConfig(name="demo", market_type="demo")


def demo_ai(**kwargs: Any) -> DemoAI:
    return DemoAI(DemoAIConfig(name="demo", **kwargs))


# ------------------------------------------------------------------------------- the config


def test_the_batch_size_is_ten_by_default() -> None:
    assert AIConfig(name="demo").batch_size == 10


def test_the_batch_size_must_be_positive() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        AIConfig(name="demo", batch_size=0)


def test_the_batch_size_is_capped() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        AIConfig(name="demo", batch_size=1000)


def test_the_batch_mode_defaults_to_per_listing() -> None:
    assert AIConfig(name="demo").batch_mode == "per_listing"


def test_the_batch_mode_is_one_of_the_two() -> None:
    assert AIConfig(name="demo", batch_mode="batched").batch_mode == "batched"
    with pytest.raises(ValueError, match="batch_mode"):
        AIConfig(name="demo", batch_mode="sometimes")


# ------------------------------------------------------------------------------- the fallback


def test_the_default_backend_asks_one_listing_at_a_time(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    ai = demo_ai()
    verdicts = ai.evaluate_batch(
        listings, item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    # three requests, one per listing: the backend does not know about batches
    assert len(ai.requests) == 3
    assert set(verdicts) == {"1", "2", "3"}
    assert all(v.verdict == "INTEREST" for v in verdicts.values())


def test_the_default_backend_asks_the_same_way_as_evaluate(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    ai = demo_ai()
    ai.evaluate_batch(
        listings, item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    prompt = ai.requests[0]["prompt"]
    assert "wants to buy a bike" in prompt


# ------------------------------------------------------------------------------- a batched backend


class BatchAI(DemoAI):
    """A backend that answers for a whole batch in one request."""

    supports_batch = True

    def complete(  # type: ignore[override]
        self: "BatchAI",
        system: str,
        prompt: str,
        image: Any = None,
        timeout: float | None = None,
        images: Any = (),
    ) -> str:
        self.requests.append(
            {"system": system, "prompt": prompt, "image": image, "timeout": timeout, "images": []}
        )
        # one JSON object per listing, in one answer
        return json.dumps(
            [
                {
                    "listing_id": listing_id,
                    "verdict": "INTEREST",
                    "confidence": 0.8,
                    "reasoning": "a good bike",
                }
                for listing_id in self.batch_ids
            ]
        )


def batched_ai(**kwargs: Any) -> BatchAI:
    return BatchAI(DemoAIConfig(name="demo", batch_mode="batched", **kwargs))


def test_a_batched_backend_asks_once(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    ai = batched_ai()
    ai.batch_ids = ["1", "2", "3"]
    verdicts = ai.evaluate_batch(
        listings, item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    assert len(ai.requests) == 1
    assert set(verdicts) == {"1", "2", "3"}


def test_the_batch_prompt_names_every_listing(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    ai = batched_ai()
    ai.batch_ids = ["1", "2", "3"]
    ai.evaluate_batch(
        listings, item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    prompt = ai.requests[0]["prompt"]
    for listing in listings:
        assert listing.title in prompt


def test_the_batch_prompt_carries_the_rules(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    ai = batched_ai()
    ai.batch_ids = ["1"]
    ai.batch_rules = "Only solid wood furniture is interesting."
    ai.evaluate_batch(
        [listings[0]], item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    assert "solid wood furniture" in ai.requests[0]["prompt"]


def test_a_listing_the_model_skipped_is_asked_for_again(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    class PartialAI(BatchAI):
        def complete(  # type: ignore[override]
            self: "PartialAI",
            system: str,
            prompt: str,
            image: Any = None,
            timeout: float | None = None,
            images: Any = (),
        ) -> str:
            self.requests.append({"system": system, "prompt": prompt})
            if len(self.requests) == 1:
                # the model answered for the first listing of the batch only
                return json.dumps(
                    [
                        {
                            "listing_id": "1",
                            "verdict": "INTEREST",
                            "confidence": 0.9,
                            "reasoning": "yes",
                        }
                    ]
                )
            # asked about one listing at a time: the ordinary answer
            return "Rating 4: Good match."

    ai = PartialAI(DemoAIConfig(name="demo", batch_mode="batched"))
    ai.batch_ids = ["1", "2", "3"]
    verdicts = ai.evaluate_batch(
        listings, item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    # the two the model skipped were asked for again, one at a time
    assert len(ai.requests) == 3
    assert set(verdicts) == {"1", "2", "3"}


def test_a_listing_the_model_skipped_is_not_lost_when_the_fallback_fails(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    class BrokenAI(BatchAI):
        def complete(  # type: ignore[override]
            self: "BrokenAI",
            system: str,
            prompt: str,
            image: Any = None,
            timeout: float | None = None,
            images: Any = (),
        ) -> str:
            self.requests.append({"system": system, "prompt": prompt})
            return "I am sorry."

    ai = BrokenAI(DemoAIConfig(name="demo", batch_mode="batched"))
    ai.batch_ids = ["1", "2", "3"]
    verdicts = ai.evaluate_batch(
        listings, item_config, marketplace_config, tenant_store, Counter(tenant_store)
    )
    # nothing was answered: no listing is lost, none is answered either
    assert verdicts == {}


# ------------------------------------------------------------------------------- counting


def test_the_tokens_of_a_batch_are_counted(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    class UsageAI(BatchAI):
        def complete(  # type: ignore[override]
            self: "UsageAI",
            system: str,
            prompt: str,
            image: Any = None,
            timeout: float | None = None,
            images: Any = (),
        ) -> str:
            self.last_usage = (1200, 300)
            return super().complete(system, prompt, image, timeout, images)

    ai = UsageAI(DemoAIConfig(name="demo", batch_mode="batched"))
    ai.batch_ids = ["1", "2", "3"]
    counter = Counter(tenant_store)
    ai.evaluate_batch(listings, item_config, marketplace_config, tenant_store, counter)
    counts = counter.since(0)
    assert counts["bike"][CounterItem.AI_INPUT_TOKENS.value] == 1200
    assert counts["bike"][CounterItem.AI_OUTPUT_TOKENS.value] == 300


def test_the_cost_of_a_batch_is_counted(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    class UsageAI(BatchAI):
        def complete(  # type: ignore[override]
            self: "UsageAI",
            system: str,
            prompt: str,
            image: Any = None,
            timeout: float | None = None,
            images: Any = (),
        ) -> str:
            self.last_usage = (1000, 1000)
            return super().complete(system, prompt, image, timeout, images)

    ai = UsageAI(
        DemoAIConfig(
            name="demo", batch_mode="batched", cost_per_1k_input=0.001, cost_per_1k_output=0.002
        )
    )
    ai.batch_ids = ["1", "2", "3"]
    counter = Counter(tenant_store)
    ai.evaluate_batch(listings, item_config, marketplace_config, tenant_store, counter)
    # $0.001 per 1,000 input tokens and $0.002 per 1,000 output ones: 1,000 of each
    assert counter.cost(CounterItem.AI_COST_USD, "bike") == pytest.approx(0.003)


def test_a_batch_without_a_price_costs_nothing(
    listings: List[Listing],
    item_config: DemoItemConfig,
    marketplace_config: DemoMarketplaceConfig,
    tenant_store: Any,
) -> None:
    class UsageAI(BatchAI):
        def complete(  # type: ignore[override]
            self: "UsageAI",
            system: str,
            prompt: str,
            image: Any = None,
            timeout: float | None = None,
            images: Any = (),
        ) -> str:
            self.last_usage = (1000, 1000)
            return super().complete(system, prompt, image, timeout, images)

    ai = UsageAI(DemoAIConfig(name="demo", batch_mode="batched"))
    ai.batch_ids = ["1"]
    counter = Counter(tenant_store)
    ai.evaluate_batch(listings, item_config, marketplace_config, tenant_store, counter)
    assert counter.cost(CounterItem.AI_COST_USD, "bike") == 0.0


# ------------------------------------------------------------------------------- the base class


def test_a_backend_without_batches_says_so() -> None:
    assert AIBackend.supports_batch is False


def test_a_backend_with_batches_says_so() -> None:
    class Batched(AIBackend):
        supports_batch = True

    assert Batched.supports_batch is True


def test_the_batch_size_of_a_backend_is_its_config() -> None:
    ai = demo_ai(batch_size=3)
    assert ai.batch_size == 3
