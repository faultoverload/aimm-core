"""An auction that ended: its state, the price it ended at and when it ended.

A listing of an auction does not sell or stay available: it ends, at a price (the winning
bid, or the reserve that was not met). aimm had no way to say that: a listing's state was
``available``, ``pending``, ``sold`` or ``unknown``, and no price was kept for an auction
that closed.

The state ``ended`` and the two fields of an evaluation record (``final_price`` and
``ended_at``) say it. A marketplace that reads the auction's page sets them, in
``check_status``; the engine saves them.
"""

from __future__ import annotations

import time
from typing import List

from aimm_core.engine.pipeline import status_candidates
from aimm_core.evaluations import (
    ENDED,
    NOTIFIED,
    SOLD,
    EvaluationRecord,
    record_evaluation,
    update_evaluation,
)
from aimm_core.store import StoreScope
from aimm_core.testing import demo_listing

# the current time: the records are saved with it, so they do not expire at once
NOW = time.time()


# --- the record ----------------------------------------------------------------------------


def test_a_record_has_no_final_price_until_it_ends() -> None:
    """A listing that is still available has no final price and no end time."""
    record = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW)
    assert record.final_price == ""
    assert record.ended_at == 0.0


def test_a_record_keeps_its_final_price_and_end_time() -> None:
    """The fields survive a round trip through the store."""
    record = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW)
    record.state = ENDED
    record.final_price = "$250"
    record.ended_at = 1234.5
    again = EvaluationRecord.from_dict(record.to_dict())
    assert again.state == ENDED
    assert again.final_price == "$250"
    assert again.ended_at == 1234.5


def test_a_record_without_the_new_fields_can_still_be_read() -> None:
    """A record saved before the change is read without the new fields."""
    old = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW)
    value = old.to_dict()
    value.pop("final_price", None)
    value.pop("ended_at", None)
    again = EvaluationRecord.from_dict(value)
    assert again.final_price == ""
    assert again.ended_at == 0.0


def test_the_final_price_and_the_end_time_are_saved(tenant_store: StoreScope) -> None:
    """The engine saves what the marketplace found."""
    record = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW)
    record_evaluation(tenant_store, record)
    saved = update_evaluation(
        tenant_store,
        "demo",
        "1",
        "bike",
        state=ENDED,
        final_price="$250",
        ended_at=1234.5,
        now=NOW + 100,
    )
    assert saved is not None
    assert saved.state == ENDED
    assert saved.final_price == "$250"
    assert saved.ended_at == 1234.5
    # the decision itself is unchanged
    assert saved.stage == NOTIFIED


def test_a_later_decision_keeps_the_final_price(tenant_store: StoreScope) -> None:
    """A listing decided on again keeps what the status check found."""
    record = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW)
    record_evaluation(tenant_store, record)
    update_evaluation(
        tenant_store,
        "demo",
        "1",
        "bike",
        state=ENDED,
        final_price="$250",
        ended_at=1234.5,
        now=NOW + 100,
    )
    again = EvaluationRecord.from_listing(
        demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW + 200
    )
    record_evaluation(tenant_store, again)
    saved = update_evaluation(tenant_store, "demo", "1", "bike", now=NOW + 300)
    assert saved is not None
    assert saved.final_price == "$250"
    assert saved.ended_at == 1234.5


# --- the status check ------------------------------------------------------------------------


def _notified(listing_id: str, now: float) -> EvaluationRecord:
    """A notified listing, seen in the search results 60 seconds ago.

    It was last checked a day ago, so the status check asks about it again.
    """
    record = EvaluationRecord.from_listing(
        demo_listing(listing_id), item="bike", stage=NOTIFIED, now=now - 60
    )
    record.checked = now - 24 * 60 * 60
    return record


def test_an_ended_auction_is_not_checked_again() -> None:
    """An auction that ended will not change: it is not checked again."""
    ended = _notified("1", NOW)
    ended.state = ENDED
    sold = _notified("2", NOW)
    sold.state = SOLD
    still = _notified("3", NOW)
    still.state = "available"
    picked = status_candidates([ended, sold, still], NOW)
    assert [r.id for r in picked.get("demo", [])] == ["3"]


def test_a_listing_with_an_end_time_is_not_checked_again() -> None:
    """A listing whose end time is known is not checked again."""
    record = _notified("1", NOW)
    record.ended_at = NOW - 30
    assert status_candidates([record], NOW) == {}


def test_a_listing_that_is_still_available_is_checked() -> None:
    """A listing that is still available is checked, as before."""
    record = _notified("1", NOW)
    record.state = "available"
    assert [r.id for r in status_candidates([record], NOW).get("demo", [])] == ["1"]


# --- the status stage ------------------------------------------------------------------------


class _AuctionMarketplace:
    """A marketplace whose listings are auctions that end."""

    def check_status(
        self: "_AuctionMarketplace", records: List[EvaluationRecord], as_of: float | None = None
    ) -> int:
        for record in records:
            record.state = ENDED
            record.final_price = "$250"
            record.ended_at = 1234.5
            record.checked = time.time()
        return len(records)


def test_the_status_stage_saves_the_final_price_and_the_end_time(
    tenant_store: StoreScope,
) -> None:
    """What a marketplace found about an auction is kept."""
    record = EvaluationRecord.from_listing(demo_listing("1"), item="bike", stage=NOTIFIED, now=NOW)
    record_evaluation(tenant_store, record)

    marketplace = _AuctionMarketplace()
    records = [EvaluationRecord.from_dict(record.to_dict())]
    read = marketplace.check_status(records, None)
    assert read == 1
    assert records[0].state == ENDED
    assert records[0].final_price == "$250"
    assert records[0].ended_at == 1234.5

    saved = update_evaluation(
        tenant_store,
        "demo",
        "1",
        "bike",
        state=records[0].state,
        final_price=records[0].final_price,
        ended_at=records[0].ended_at,
        now=NOW + 100,
    )
    assert saved is not None
    assert saved.final_price == "$250"
    assert saved.ended_at == 1234.5
