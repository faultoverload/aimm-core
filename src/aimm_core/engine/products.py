"""The engine's writes into the product tables: the listings it sees and what it decides.

AIMM keeps what it needs for its own work in its ``cache`` and ``evaluations`` tables. The
product tables (``listings`` and ``verdicts``, A1 section 4.2) are what the API and the viewer
read, so the engine writes them **as it goes**:

* every listing a search finds is upserted into ``listings``: all that the collector gave
  (price, bids, end time, lot, photos, description, location) and, in ``raw``, whatever has no
  column of its own (the collector's ``extras``). A listing is one row per
  ``(source, "<source>:<native-id>")`` (A1 section 4.3), so a second pass updates the row (its
  last-seen time, its current bid) and never adds another;
* every decision about a listing is written to ``verdicts``: the AI's rating as
  INTEREST / MAYBE / SKIP, a listing dropped before the AI as EXCLUDED, a listing no AI
  service could rate as PENDING.

Nothing here may break a search: the writer is best effort, like the rest of the engine's
records. It says that a write failed, and goes on.
"""

from __future__ import annotations

import time
from logging import Logger
from typing import Any, Dict, Mapping, Optional

from ..batch import INTEREST, MAYBE, SKIP
from ..estate_hunter.repository import Repository, listing_identity
from ..listing import Listing

__all__ = ["EXCLUDED", "PENDING", "ProductWriter", "listing_fields", "verdict_of_score"]

#: a listing the prefilter dropped before the AI saw it
EXCLUDED = "EXCLUDED"
#: a listing that no AI service rated (yet)
PENDING = "PENDING"

# what a source says about an auction that is still going (``extras["status_raw"]``)
_OPEN_STATES = ("", "open", "active", "available")
# the states of a listing that is over; a search page that still lists it does not reopen it
_OVER = ("ended", "sold", "won")


def verdict_of_score(score: int) -> str:
    """The verdict a rating on the scale of 1 to 5 stands for (the AI backend's own rule)."""
    if score >= 4:
        return INTEREST
    if score == 3:
        return MAYBE
    return SKIP


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def product_identity(marketplace: str, listing_id: str) -> str:
    """The identity of a listing: ``"<source>:<native-id>"`` (A1 rule 1)."""
    prefix = f"{marketplace}:"
    if listing_id.startswith(prefix):
        return listing_id
    return listing_identity(marketplace, listing_id)


def listing_fields(listing: Listing, url: str) -> Dict[str, Any]:
    """The arguments of ``Repository.upsert_listing`` for a listing, as the engine saw it."""
    extras: Mapping[str, Any] = listing.extras or {}
    price = listing.price_value
    currency = _text(extras.get("price_currency")) or ("USD" if price is not None else "")
    images = [image for image in listing.images if image]
    if listing.image and listing.image not in images:
        images.insert(0, listing.image)
    status_raw = _text(extras.get("status_raw")).strip().lower()
    bid_count = _number(extras.get("bid_count"))
    raw: Dict[str, Any] = dict(extras)
    # what the listing carries that the table has no column for
    for name in ("condition", "post_date", "delivery"):
        value = getattr(listing, name, "")
        if value and name not in raw:
            raw[name] = value
    return {
        "source_id": listing.marketplace,
        "source_listing_id": product_identity(listing.marketplace, listing.id),
        "url": url,
        "title": listing.title,
        "description": listing.description,
        "price": price,
        "currency": currency or None,
        "bid_count": int(bid_count) if bid_count is not None else None,
        "end_time": _number(extras.get("end_time")),
        "final_price": _number(extras.get("final_price")),
        "status": "active" if status_raw in _OPEN_STATES else "ended",
        "location_text": _text(extras.get("location_text")) or listing.location,
        "pickup_address": _text(extras.get("pickup_address")),
        "distance_miles": listing.distance_miles,
        "seller": listing.seller,
        "seller_id": listing.seller_id,
        "agency": _text(extras.get("agency")),
        "auction_name": _text(extras.get("auction_name")),
        "lot_id": _text(extras.get("lot_id")),
        "images": images,
        "raw": raw,
    }


class ProductWriter:
    """Writes the listings the engine sees and the verdicts it reaches."""

    def __init__(self, repository: Repository, logger: Optional[Logger] = None) -> None:
        self.repository = repository
        self.logger = logger
        # the hunts this process has already made sure of
        self._hunts: set[str] = set()

    def _failed(self, what: str, error: Exception) -> None:
        if self.logger is not None:
            self.logger.warning(f"Could not write the {what}: {error}")

    def ensure_hunt(self, hunt_id: str) -> None:
        """Make sure the hunt a listing points at is there (the foreign key needs it)."""
        if not hunt_id or hunt_id in self._hunts:
            return
        if self.repository.get_hunt(hunt_id) is None:
            self.repository.add_hunt(hunt_id, hunt_id, tenant=hunt_id)
        self._hunts.add(hunt_id)

    def record_listing(
        self, listing: Listing, url: str, *, hunt_id: str, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Upsert a listing the engine saw; the row, with ``is_new``, or None on a failure."""
        try:
            self.ensure_hunt(hunt_id)
            fields = listing_fields(listing, url)
            stored = self.repository.get_listing_by_identity(
                fields["source_id"], fields["source_listing_id"]
            )
            if stored is not None and stored["status"] in _OVER and fields["status"] == "active":
                # a status check said it is over; a search page that still lists it does not
                # reopen it
                fields["status"] = stored["status"]
            return self.repository.upsert_listing(
                hunt_id=hunt_id,
                last_seen_at=now if now is not None else time.time(),
                **fields,
            )
        except Exception as error:
            self._failed("listing", error)
            return None

    def record_verdict(
        self,
        listing: Listing,
        verdict: str,
        *,
        hunt_id: str,
        reasoning: str = "",
        confidence: Optional[float] = None,
        model: str = "",
        evaluator: str = "",
    ) -> None:
        """Write what was decided about a listing (the listing must have been recorded)."""
        try:
            found = self.repository.get_listing_by_identity(
                listing.marketplace, product_identity(listing.marketplace, listing.id)
            )
            if found is None:
                return
            self.repository.add_verdict(
                listing_id=int(found["id"]),
                hunt_id=hunt_id,
                verdict=verdict,
                confidence=confidence,
                reasoning=reasoning,
                rules_version=self.repository.current_rule_version(),
                model=model,
                evaluator=evaluator,
            )
        except Exception as error:
            self._failed("verdict", error)

    def mark_over(
        self,
        marketplace: str,
        listing_id: str,
        status: str,
        *,
        final_price: Optional[float] = None,
        closed_at: Optional[float] = None,
    ) -> None:
        """A status check found the listing over (sold or ended)."""
        try:
            found = self.repository.get_listing_by_identity(
                marketplace, product_identity(marketplace, listing_id)
            )
            if found is not None:
                self.repository.set_status(
                    int(found["id"]), status, final_price=final_price, closed_at=closed_at
                )
        except Exception as error:
            self._failed("status of a listing", error)
