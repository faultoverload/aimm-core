"""Listings: what identifies one, and its cache."""

from __future__ import annotations

from dataclasses import asdict

from aimm_core.listing import Listing
from aimm_core.store import StoreScope
from aimm_core.testing import MemoryStore
from tests.conftest import demo_listing


def test_the_hash_ignores_what_changes_between_searches() -> None:
    listing = demo_listing("1")
    same = demo_listing(
        "1",
        post_url="https://demo.example/item/1?ref=another-search",
        image="https://demo.example/photo.jpg",
        post_date="2026-10-01T10:00:00",
        delivery="shipping",
        seller_parsed=True,
    )
    assert listing.hash == same.hash
    assert listing.hash != demo_listing("1", price="$90").hash
    assert listing.content == ("Road bike", "", "$100")


def test_how_much_is_known_about_the_seller() -> None:
    assert demo_listing("1").seller_state == ""
    assert demo_listing("1", seller_info={"seller": {"id": "9"}}).seller_state == "listing"
    checked = {"seller": {"id": "9", "profile_checked": True}}
    assert demo_listing("1", seller_info=checked).seller_state == "profile"


def test_listings_are_cached_by_their_url(aimm_cache: StoreScope) -> None:
    listing = demo_listing("1", description="a fine bike")
    listing.to_cache("https://demo.example/item/1?ref=search", aimm_cache)
    cached = Listing.from_cache("https://demo.example/item/1?ref=other", aimm_cache)
    assert cached == listing
    # owned by its marketplace, for its data policy
    assert aimm_cache.evict(owner="demo") == 1
    listing.to_cache("https://demo.example/item/1?ref=search", aimm_cache)
    Listing.forget("https://demo.example/item/1", aimm_cache)
    assert Listing.from_cache("https://demo.example/item/1", aimm_cache) is None
    # nothing is cached without a store
    listing.to_cache("https://demo.example/item/1", None)
    assert Listing.from_cache("https://demo.example/item/1", None) is None


def test_cached_details_older_than_a_max_age_are_not_used() -> None:
    store = MemoryStore()
    store.clock = lambda: 1000.0
    demo_listing("1").to_cache("https://demo.example/item/1", store.shared)
    store.clock = lambda: 1100.0
    assert Listing.from_cache("https://demo.example/item/1", store.shared, max_age=200)
    assert Listing.from_cache("https://demo.example/item/1", store.shared, max_age=50) is None


def test_a_cached_value_of_another_shape_is_not_a_listing(aimm_cache: StoreScope) -> None:
    aimm_cache.set(("listing-details", "https://demo.example/item/2"), {"title": "only"})
    assert Listing.from_cache("https://demo.example/item/2", aimm_cache) is None
    assert Listing.from_cache("https://demo.example/item/3", aimm_cache) is None


def test_extras_carry_source_specific_data_and_are_not_shared_between_listings() -> None:
    first, second = demo_listing("1"), demo_listing("2")
    assert first.extras == {}
    first.extras["end_time"] = 1_790_000_000
    assert second.extras == {}
    with_extras = demo_listing("3", extras={"current_bid": 25.0, "bid_count": 3})
    assert with_extras.extras == {"current_bid": 25.0, "bid_count": 3}


def test_the_hash_ignores_extras() -> None:
    listing = demo_listing("1")
    assert listing.hash == demo_listing("1", extras={"bid_count": 7, "end_time": 1}).hash


def test_extras_survive_the_cache(aimm_cache: StoreScope) -> None:
    extras = {"end_time": 1_790_000_000, "pickup_address": "1 Main St", "image_urls": ["a", "b"]}
    demo_listing("1", extras=extras).to_cache("https://demo.example/item/1", aimm_cache)
    cached = Listing.from_cache("https://demo.example/item/1", aimm_cache)
    assert cached is not None
    assert cached.extras == extras


def test_details_cached_before_extras_existed_still_load(aimm_cache: StoreScope) -> None:
    old = {
        k: v for k, v in asdict(demo_listing("1")).items() if k != "extras"
    }  # a cache entry written by a core without extras
    aimm_cache.set(Listing.cache_key("https://demo.example/item/1"), old)
    cached = Listing.from_cache("https://demo.example/item/1", aimm_cache)
    assert cached is not None
    assert cached.extras == {}
