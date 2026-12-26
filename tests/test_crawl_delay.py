"""A host's minimum gap between requests: the crawl delay.

A marketplace that says how long its host wants between requests (``crawl_delay``) is
polite to that host: aimm never starts a request to the host sooner than that, even when
several hunts (tenants) search it at once. ``jitter`` adds a random extra gap, so the
requests of one host do not all come at the same moment.

The gap belongs to the **host**, not to one hunt: two marketplaces that read the same site
share one gap.
"""

from __future__ import annotations

import time
from typing import Any, List

import pytest

from aimm_core.engine.crawl_delay import HostGates
from aimm_core.engine.providers import ProviderPool
from aimm_core.engine.schedule import next_interval
from aimm_core.marketplaces.base import host_of
from aimm_core.plugins import ResourcePool
from aimm_core.testing import DemoMarketplace, MemoryStore

# --- the gate -------------------------------------------------------------------------------


def test_the_gate_waits_for_the_gap_of_its_host() -> None:
    """The first request to a host goes at once; the next one waits for the gap."""
    gates = HostGates()
    now = time.monotonic()
    gates.enter("example.com", 5.0, now)
    # the next request may not start before the gap has passed
    assert gates.wait_time("example.com", 5.0, now) == 5.0
    assert gates.wait_time("example.com", 5.0, now + 2.0) == 3.0
    assert gates.wait_time("example.com", 5.0, now + 5.0) == 0.0


def test_the_gate_keeps_every_host_of_its_own() -> None:
    """Two hosts do not wait for each other."""
    gates = HostGates()
    now = time.monotonic()
    gates.enter("example.com", 5.0, now)
    assert gates.wait_time("other.com", 5.0, now) == 0.0


def test_the_gate_waits_for_the_longest_gap_it_was_given() -> None:
    """A host asked for a longer gap keeps the longer one."""
    gates = HostGates()
    now = time.monotonic()
    gates.enter("example.com", 5.0, now)
    gates.enter("example.com", 20.0, now + 1.0)
    assert gates.wait_time("example.com", 20.0, now + 1.0) == 20.0


def test_the_jitter_is_added_to_the_gap() -> None:
    """The jitter makes the gap longer, never shorter."""
    gates = HostGates()
    now = time.monotonic()
    gates.enter("example.com", 5.0, now, jitter=2.0)
    assert gates.wait_time("example.com", 5.0, now, jitter=2.0) >= 5.0


def test_a_host_that_is_not_gated_is_never_delayed() -> None:
    """A host with no gap is not delayed."""
    gates = HostGates()
    now = time.monotonic()
    gates.enter("example.com", 0.0, now)
    assert gates.wait_time("example.com", 0.0, now) == 0.0


def test_a_gate_forgets_a_host_it_is_told_to_forget() -> None:
    """A host that is gone is no longer gated."""
    gates = HostGates()
    now = time.monotonic()
    gates.enter("example.com", 5.0, now)
    gates.forget("example.com")
    assert gates.wait_time("example.com", 5.0, now) == 0.0


# --- the marketplace ---------------------------------------------------------------------


def test_a_marketplace_without_a_crawl_delay_is_not_gated() -> None:
    """A marketplace that says nothing about its host is not delayed."""
    assert DemoMarketplace.crawl_delay == 0.0
    assert DemoMarketplace.jitter == 0.0
    # the demo marketplace names no host: its own market type is the host
    assert DemoMarketplace.host == ""


def test_the_host_of_a_marketplace_is_its_market_type_by_default() -> None:
    """A marketplace that names no host is gated under its own market type."""
    assert host_of(DemoMarketplace()) == "demo"


def test_a_marketplace_that_names_a_host_uses_it() -> None:
    """A marketplace that names its host is gated under that name."""

    class Named(DemoMarketplace):
        market_type = "named"
        host = "example.com"

    assert host_of(Named()) == "example.com"


# --- the gate in the engine --------------------------------------------------------------


class _SlowMarketplace(DemoMarketplace):
    """A marketplace whose host wants a gap between requests."""

    market_type = "slow"
    host = "slow.example.com"
    crawl_delay = 30.0
    jitter = 0.0


class _OtherSlowMarketplace(DemoMarketplace):
    """Another marketplace reading the same host."""

    market_type = "slow2"
    host = "slow.example.com"
    crawl_delay = 30.0
    jitter = 0.0


class _FastMarketplace(DemoMarketplace):
    """A marketplace reading another host, with no gap of its own."""

    market_type = "fast"
    host = "fast.example.com"
    crawl_delay = 0.0
    jitter = 0.0


def _pool(gates: HostGates) -> ProviderPool:
    return ProviderPool(MemoryStore().shared, ResourcePool(), gates=gates)


def _config() -> Any:
    """A marketplace section config: the demo one."""
    return DemoMarketplace.get_config(name="demo")


def test_two_marketplaces_of_the_same_host_share_one_gap() -> None:
    """A second marketplace of the same host waits for the first one's request."""
    gates = HostGates()
    now = time.monotonic()
    pool = _pool(gates)
    first = pool.get("marketplace", _SlowMarketplace, _config(), _SlowMarketplace, "tenant-a")
    second = pool.get(
        "marketplace", _OtherSlowMarketplace, _config(), _OtherSlowMarketplace, "tenant-b"
    )
    # the two marketplaces read the same host, so they share the gap
    assert first.gate_host() == second.gate_host() == "slow.example.com"
    gates.enter(first.gate_host(), 30.0, now)
    assert gates.wait_time(second.gate_host(), 30.0, now) == 30.0


def test_marketplaces_of_different_hosts_do_not_share_a_gap() -> None:
    """Two hosts are gated apart."""
    gates = HostGates()
    now = time.monotonic()
    pool = _pool(gates)
    slow = pool.get("marketplace", _SlowMarketplace, _config(), _SlowMarketplace, "tenant-a")
    fast = pool.get("marketplace", _FastMarketplace, _config(), _FastMarketplace, "tenant-a")
    assert slow.gate_host() != fast.gate_host()
    gates.enter(slow.gate_host(), 30.0, now)
    assert gates.wait_time(fast.gate_host(), 0.0, now) == 0.0


def test_a_call_to_a_gated_host_waits_for_the_gap() -> None:
    """The engine waits for the host's gap before it calls a marketplace."""
    gates = HostGates()
    pool = _pool(gates)
    handle = pool.get("marketplace", _SlowMarketplace, _config(), _SlowMarketplace, "tenant-a")
    slept: List[float] = []
    gates.now = lambda: 1000.0  # type: ignore[assignment]
    handle.sleep = lambda seconds: slept.append(seconds)  # type: ignore[method-assign]
    # the first request to a host goes at once
    handle.call_sync(lambda: "done")
    assert slept == []
    # the second one waits for the gap
    handle.call_sync(lambda: "done again")
    assert slept == [30.0]


def test_a_call_to_a_host_without_a_gap_does_not_wait() -> None:
    """A marketplace with no crawl delay is never delayed."""
    gates = HostGates()
    pool = _pool(gates)
    handle = pool.get("marketplace", _FastMarketplace, _config(), _FastMarketplace, "tenant-a")
    slept: List[float] = []
    gates.now = lambda: 1000.0  # type: ignore[assignment]
    handle.sleep = lambda seconds: slept.append(seconds)  # type: ignore[method-assign]
    handle.call_sync(lambda: "done")
    handle.call_sync(lambda: "done again")
    assert slept == []


# --- the search interval -----------------------------------------------------------------


def test_the_search_interval_is_never_shorter_than_the_crawl_delay() -> None:
    """A marketplace's crawl delay is the minimum gap between two of its searches."""
    # a hunt that wants to search every 10 seconds must not search a host that wants 60
    due = next_interval(0, 10, None, rng=None, minimum=60.0)
    assert due >= 60.0


def test_the_search_interval_keeps_its_own_minimum() -> None:
    """Without a crawl delay the interval is the one the hunt asked for."""
    assert next_interval(100, 600, 900, None, minimum=0.0) >= 100 + 600
    assert next_interval(100, 600, 900, None, minimum=0.0) <= 100 + 900


def test_the_search_interval_minimum_does_not_shorten_the_interval() -> None:
    """A minimum shorter than the interval changes nothing."""
    assert next_interval(0, 600, None, None, minimum=5.0) >= 600


@pytest.mark.parametrize("stretch", [1.0, 3.0])
def test_the_search_interval_minimum_survives_the_stretch(stretch: float) -> None:
    """A stretched interval is stretched, but never below the crawl delay."""
    assert next_interval(0, 10, None, None, stretch=stretch, minimum=60.0) >= 60.0
