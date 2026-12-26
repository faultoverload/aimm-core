"""Price and distance ceilings: applied on the search page's rows, before any page or AI call."""

from __future__ import annotations

from typing import Any

import pytest

from aimm_core.evaluations import EXCLUDED, NOTIFIED, iter_evaluations
from aimm_core.listing import Listing
from aimm_core.store import StoreScope
from aimm_core.testing import DemoMarketplace, MemoryStore, demo_listing
from tests.conftest import DemoItemConfig, DemoMarketplaceConfig
from tests.engine_util import base_config, run, single, stock, tenant_config


def _marketplace(store: StoreScope | None = None, **kwargs: Any) -> DemoMarketplace:
    mp = DemoMarketplace()
    mp.configure(DemoMarketplaceConfig(name="demo", search_city=["houston"], **kwargs))
    mp.store = MemoryStore().shared if store is None else store
    return mp


def _item_config(**kwargs: Any) -> DemoItemConfig:
    return DemoItemConfig(name="bike", search_phrases=["bike"], **kwargs)


@pytest.mark.parametrize(
    ("price", "value"),
    [
        ("$350", 350.0),
        ("$1,250.00", 1250.0),
        ("350 USD", 350.0),
        ("USD 12.5", 12.5),
        ("$100 - $200", 100.0),
        ("Free", 0.0),
        ("free", 0.0),
        ("", None),
        ("Contact for price", None),
        ("Call us", None),
    ],
)
def test_the_price_value_is_read_from_the_displayed_price(price: str, value: float | None) -> None:
    assert demo_listing("1", price=price).price_value == value


def test_the_price_value_prefers_what_the_marketplace_gave() -> None:
    assert demo_listing("1", price="$350", extras={"price_value": 351.5}).price_value == 351.5
    # a value that is not a number is not trusted: the displayed price is read instead
    assert demo_listing("1", price="$350", extras={"price_value": "cheap"}).price_value == 350.0
    assert demo_listing("1", price="$350", extras={"price_value": True}).price_value == 350.0


def test_the_distance_comes_from_the_extras() -> None:
    assert demo_listing("1").distance_miles is None
    assert demo_listing("1", extras={"distance_miles": 12.5}).distance_miles == 12.5
    assert demo_listing("1", extras={"distance_miles": 7}).distance_miles == 7.0
    assert demo_listing("1", extras={"distance_miles": "near"}).distance_miles is None


@pytest.mark.parametrize("name", ["max_price_value", "max_distance_miles"])
@pytest.mark.parametrize("value", [-1, "cheap", True, [5]])
def test_the_ceilings_must_be_numbers_of_zero_or_more(name: str, value: Any) -> None:
    with pytest.raises(ValueError, match=name):
        _item_config(**{name: value})


def test_the_ceilings_are_numbers() -> None:
    item = _item_config(max_price_value=500, max_distance_miles=40)
    assert (item.max_price_value, item.max_distance_miles) == (500.0, 40.0)
    assert isinstance(item.max_price_value, float)


def test_a_listing_over_the_price_ceiling_is_excluded() -> None:
    mp = _marketplace(max_price_value=500)
    item = _item_config()
    assert mp.exclusion_reason(demo_listing("1", price="$1,250.00"), item) == (
        "over the price ceiling: $1,250.00 > 500"
    )
    # at the ceiling, or below it, a listing stays
    assert mp.exclusion_reason(demo_listing("2", price="$500"), item) is None
    assert mp.exclusion_reason(demo_listing("3", price="$20"), item) is None
    assert mp.exclusion_reason(demo_listing("4", price="Free"), item) is None


def test_a_listing_with_no_price_is_not_excluded_for_it() -> None:
    mp = _marketplace(max_price_value=500)
    item = _item_config()
    # an unknown price is not a high price: only a price that is read can exclude
    assert mp.exclusion_reason(demo_listing("1", price=""), item) is None
    assert mp.exclusion_reason(demo_listing("2", price="Contact for price"), item) is None


def test_the_ceiling_applies_before_the_description_is_read() -> None:
    mp = _marketplace(max_price_value=500)
    reason = mp.exclusion_reason(
        demo_listing("1", price="$900"), _item_config(), description_available=False
    )
    assert reason is not None and reason.startswith("over the price ceiling")


def test_the_price_ceiling_is_the_items_or_else_the_marketplaces() -> None:
    mp = _marketplace(max_price_value=500)
    listing = demo_listing("1", price="$700")
    assert mp.exclusion_reason(listing, _item_config()) is not None
    assert mp.exclusion_reason(listing, _item_config(max_price_value=800)) is None
    assert _marketplace().exclusion_reason(listing, _item_config()) is None


def test_a_price_in_another_currency_is_not_compared() -> None:
    mp = _marketplace(max_price_value=500, currency=["USD"])
    euro = demo_listing(
        "1", price="900 EUR", extras={"price_value": 900.0, "price_currency": "EUR"}
    )
    dollar = demo_listing(
        "2", price="$900", extras={"price_value": 900.0, "price_currency": "USD"}
    )
    assert mp.exclusion_reason(euro, _item_config()) is None
    assert mp.exclusion_reason(dollar, _item_config()) is not None


def test_a_listing_too_far_away_is_excluded() -> None:
    mp = _marketplace(max_distance_miles=40)
    item = _item_config()
    far = demo_listing("1", extras={"distance_miles": 52.3})
    assert mp.exclusion_reason(far, item) == "too far: 52.3 miles > 40"
    assert mp.exclusion_reason(demo_listing("2", extras={"distance_miles": 40}), item) is None
    assert mp.exclusion_reason(demo_listing("3", extras={"distance_miles": 3.2}), item) is None
    # an unknown distance is not a long one
    assert mp.exclusion_reason(demo_listing("4"), item) is None
    assert mp.exclusion_reason(far, _item_config(max_distance_miles=60)) is None


def test_a_marketplace_can_read_prices_its_own_way() -> None:
    class Cents(DemoMarketplace):
        def listing_price(self, item: Listing) -> float | None:
            return float(item.price) / 100 if item.price.isdigit() else None

    mp = Cents()
    mp.configure(DemoMarketplaceConfig(name="demo", search_city=["houston"], max_price_value=500))
    mp.store = MemoryStore().shared
    assert mp.exclusion_reason(demo_listing("1", price="90000"), _item_config()) is not None
    assert mp.exclusion_reason(demo_listing("2", price="40000"), _item_config()) is None


async def test_an_over_price_listing_is_never_opened_and_costs_no_ai_call() -> None:
    engine = single({**base_config(), **tenant_config(max_price_value=500)})
    engine.open()
    stock(
        engine,
        {"bike": [demo_listing("1", price="$900"), demo_listing("2", price="$300")]},
    )
    await run(engine)
    decided = {r.id: r for r in iter_evaluations(engine.store.scope("default"))}
    assert decided["1"].stage == EXCLUDED and decided["2"].stage == NOTIFIED
    assert decided["1"].reason == "over the price ceiling: $900 > 500"
    calls = engine.instances(DemoMarketplace)[0].calls
    assert "listing 1" not in calls and "listing 2" in calls
    await engine.stop()
