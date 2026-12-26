"""The minimum gap between the requests to one host.

A site may ask for a minimum gap between the requests to it (a ``Crawl-delay`` in its
robots.txt). That gap belongs to the **host**, not to one hunt: two tenants searching the
same site at the same time must not both ask at once. This module holds the gate that
keeps them apart.

The gate is one per engine, so it covers every tenant and every section of a marketplace
that shares a host. A marketplace names its host (``Marketplace.host``); marketplaces that
do not name one are gated under their own ``market_type``.

A gate has no delay of its own: a host that is not gated is never delayed.
"""

from __future__ import annotations

import random
import time
from typing import Dict, Tuple

__all__ = ["HostGates"]


class HostGates:
    """The last request of each host, and the gap it must keep.

    The times are the ones of ``time.monotonic`` (or of the clock a test gives), so that a
    change of the wall clock does not confuse the gate.
    """

    def __init__(self, rng: random.Random | None = None) -> None:
        # the clock the gate reads the time with; a test sets its own
        self.now = time.monotonic
        # the random source the jitter comes from
        self.rng = rng or random.Random()
        # host -> (when the last request started, the gap it must keep)
        self._last: Dict[str, Tuple[float, float]] = {}

    def wait_time(
        self,
        host: str,
        delay: float,
        now: float | None = None,
        jitter: float = 0.0,
    ) -> float:
        """How long a request to ``host`` must wait, in seconds (0: it may go at once).

        The gap is the one the host was last asked for, never less than the one asked for
        now. The jitter is added on top: it makes the wait longer, never shorter.
        """
        if delay <= 0 and jitter <= 0:
            return 0.0
        moment = self.now() if now is None else now
        last = self._last.get(host)
        if last is None:
            return 0.0
        last_at, last_delay = last
        gap = max(delay, last_delay)
        if gap <= 0:
            return 0.0
        # the jitter of this request is added to the gap, so the requests of one host are
        # spread out rather than all released at the same moment
        extra = self.rng.uniform(0.0, jitter) if jitter > 0 else 0.0
        wait = last_at + gap + extra - moment
        return wait if wait > 0 else 0.0

    def enter(
        self,
        host: str,
        delay: float,
        now: float | None = None,
        jitter: float = 0.0,
    ) -> None:
        """Record that a request to ``host`` starts now.

        The gap the host is asked for from now on is the longest one it was asked for, so
        that a marketplace with a short delay cannot shorten the gap of another one.
        """
        moment = self.now() if now is None else now
        gap = delay + jitter
        last = self._last.get(host)
        if last is not None:
            gap = max(gap, last[1])
        self._last[host] = (moment, gap)

    def forget(self, host: str) -> None:
        """Stop gating a host (e.g. the marketplace that used it is gone)."""
        self._last.pop(host, None)
