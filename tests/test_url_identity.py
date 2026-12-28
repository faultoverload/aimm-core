"""A listing whose identity lives in the URL's query.

Some sites put the listing's identity in the query string: PublicSurplus's auction page is
``/sms/auction/view?auc=4151430``, and two auctions of the same site share the path. The
core keeps a listing's details under the key of its URL **without the query**, so two
listings of such a site would share one key, and one auction's details would be served
for another.

A marketplace says that its identity is in the query with ``url_identity_in_query``. The
key of the cached details then keeps the query, and the two auctions have two keys.
"""

import pytest

from aimm_core.listing import Listing, url_identity
from aimm_core.marketplaces import supported_marketplaces
from aimm_core.testing import DemoMarketplace


class _QueryIdentityMarketplace(DemoMarketplace):
    """A marketplace whose listing identity lives in the URL's query."""

    market_type = "queryidentity"
    url_identity_in_query = True


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(supported_marketplaces, "queryidentity", _QueryIdentityMarketplace)


def make_listing(url: str) -> Listing:
    return Listing(
        marketplace="queryidentity",
        name="",
        id="4151430",
        title="DVD Set",
        image="",
        price="$2.00",
        post_url=url,
        location="VA",
        seller="Public Surplus",
        condition="",
        description="",
    )


def test_a_url_of_a_normal_marketplace_loses_its_query() -> None:
    url = "https://www.example.com/item/123?utm=news"
    assert url_identity("demo", url) == "https://www.example.com/item/123"


def test_a_url_of_a_marketplace_whose_identity_is_in_the_query_keeps_it() -> None:
    url = "https://www.publicsurplus.com/sms/auction/view?auc=4151430"
    assert url_identity("queryidentity", url) == url


def test_the_key_of_the_cached_details_of_two_auctions_are_different() -> None:
    one = make_listing("https://www.publicsurplus.com/sms/auction/view?auc=4151430")
    two = make_listing("https://www.publicsurplus.com/sms/auction/view?auc=4151426")
    # the marketplace says its identity is in the query, so the keys differ
    assert Listing.cache_key(one.post_url, "queryidentity") != Listing.cache_key(
        two.post_url, "queryidentity"
    )


def test_the_key_of_the_cached_details_of_a_normal_marketplace_is_unchanged() -> None:
    one = make_listing("https://www.example.com/item/123?utm=news")
    two = make_listing("https://www.example.com/item/123?utm=other")
    # a normal marketplace keeps one key for the same page, whatever the query says
    assert Listing.cache_key(one.post_url, "demo") == Listing.cache_key(two.post_url, "demo")


def test_a_marketplace_that_is_not_installed_loses_its_query() -> None:
    url = "https://www.publicsurplus.com/sms/auction/view?auc=4151430"
    assert url_identity("not-installed", url) == "https://www.publicsurplus.com/sms/auction/view"


def test_the_details_of_two_auctions_do_not_come_apart() -> None:
    """The whole point: one auction's details are not served for another."""
    from aimm_core.testing import MemoryStore

    store = MemoryStore().shared
    one = make_listing("https://www.publicsurplus.com/sms/auction/view?auc=4151430")
    two = make_listing("https://www.publicsurplus.com/sms/auction/view?auc=4151426")
    one.title = "DVD Set"
    two.title = "Kitchen Scale"
    one.to_cache(one.post_url, store)
    two.to_cache(two.post_url, store)
    assert Listing.from_cache(one.post_url, store, market_type="queryidentity").title == (
        "DVD Set"
    )
    assert Listing.from_cache(two.post_url, store, market_type="queryidentity").title == (
        "Kitchen Scale"
    )
