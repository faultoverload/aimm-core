"""Turning the rows into the JSON the frontend reads.

The v2 viewer reads a listing from the engine's SQLite file today (see the ``reader.py``
of ``faultoverload/estate-hunter``). Its view of a listing has these fields:

    source, id, title, price, price_value, url, image, images, location, description,
    seller, stage, rating, reason, ai_comment, state, collected_at, last_seen, end_time,
    ends_in, ended, bid_count, distance_miles, pickup_address, extras

The API returns the same fields, so that the viewer becomes a client swap: the page keeps
its templates, only the data layer changes.

The other tables keep their own shapes (a hunt, a source, a run), and are serialized here
too, so that every route answers with the same kind of JSON.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

__all__ = [
    "humanize",
    "listing_view",
    "money",
    "parse_json",
    "user_action_view",
]


def humanize(seconds: float) -> str:
    """How long until something, or since it: "2d 4h", "5h 10m", "12m"."""
    seconds = int(abs(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def money(amount: Optional[float], currency: Optional[str] = None) -> str:
    """The price as the sources show it: "$1,150.00".

    An unknown price is an empty string, never a zero (A1 rule 2): a zero would pass a
    price ceiling and waste an AI call.
    """
    if amount is None:
        return ""
    text = f"${amount:,.2f}"
    if currency and currency.upper() not in ("USD",):
        text = f"{text} {currency.upper()}"
    return text


def parse_json(value: Any, default: Any = None) -> Any:
    """A JSON column as a Python value; the default when it is not JSON."""
    if value is None or value == "":
        return default if default is not None else {}
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default if default is not None else {}


def listing_view(
    row: Mapping[str, Any],
    *,
    verdict: Optional[Mapping[str, Any]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """A listing, in the shape the v2 viewer expects.

    The listing's own columns are the source of truth; ``extras`` holds what the source
    adds (auction fields, distance, the image list). A verdict, when there is one, is put
    in the fields the viewer shows as a verdict.

    The ``extras`` of a listing live in the ``raw`` column: the payload the source sent.
    The keys of that payload are the extras - the collector puts the auction's end time,
    the number of bids and the distance there - and an ``extras`` key inside it, when the
    source sent one, is read as well.
    """
    moment = time.time() if now is None else now
    raw = parse_json(row.get("raw"), {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    extras = {key: value for key, value in raw.items() if key != "extras"}
    nested = parse_json(raw.get("extras"), {}) or {}
    if isinstance(nested, dict):
        extras.update(nested)
    # the viewer reads the lot's number out of the extras; the schema keeps it in a column
    if row.get("lot_id") and not extras.get("lot_number"):
        extras["lot_number"] = str(row["lot_id"])
    images = parse_json(row.get("images"), []) or []
    local_images = parse_json(row.get("local_images"), []) or []
    end_time = row.get("end_time")
    ended = bool(end_time is not None and float(end_time) <= moment)
    price = row.get("price")
    currency = row.get("currency") or ""
    location = row.get("location_text") or ""
    if not location:
        location = ", ".join(
            part for part in (row.get("city"), row.get("state"), row.get("zip")) if part
        )
    view: Dict[str, Any] = {
        # the viewer's own fields
        "source": row.get("source_id", ""),
        "id": row.get("source_listing_id", ""),
        "title": row.get("title", "") or "",
        "price": money(price, currency),
        "price_value": float(price) if price is not None else None,
        "url": row.get("url", "") or "",
        "image": images[0] if images else "",
        "images": list(images),
        "location": location,
        "description": row.get("description", "") or "",
        "seller": row.get("seller", "") or "",
        "stage": "",
        "rating": None,
        "reason": "",
        "ai_comment": "",
        "state": row.get("status", "active") or "active",
        "collected_at": float(row.get("first_seen_at") or 0),
        "last_seen": float(row.get("last_seen_at") or 0),
        "end_time": end_time,
        "ends_in": (
            humanize(float(end_time) - moment)
            if end_time is not None and float(end_time) > moment
            else ""
        ),
        "ended": ended,
        # the columns are the source of truth, but a source may only have put the number
        # of bids in the payload: the viewer reads it either way
        "bid_count": (
            row.get("bid_count") if row.get("bid_count") is not None else extras.get("bid_count")
        ),
        "distance_miles": (
            row.get("distance_miles")
            if row.get("distance_miles") is not None
            else extras.get("distance_miles")
        ),
        "pickup_address": row.get("pickup_address", "") or extras.get("pickup_address", "") or "",
        "extras": extras,
        # what the product tables know about it
        "listing_id": row.get("id"),
        "hunt_id": row.get("hunt_id"),
        "currency": currency,
        "status": row.get("status", "active") or "active",
        "local_images": list(local_images),
        "content_hash": row.get("content_hash", "") or "",
        "final_price": row.get("final_price"),
        "closed_at": row.get("closed_at"),
        "lot_id": row.get("lot_id", "") or "",
        "auction_name": row.get("auction_name", "") or "",
        "agency": row.get("agency", "") or "",
        "city": row.get("city", "") or "",
        # the viewer's own "state" field says where the listing is in its life; the state
        # of the address is a different thing, and it keeps its own name
        "state_code": row.get("state", "") or "",
        "zip": row.get("zip", "") or "",
        "original_price": row.get("original_price"),
        "seller_id": row.get("seller_id", "") or "",
        "image_alt_text": row.get("image_alt_text", "") or "",
        "first_seen_at": float(row.get("first_seen_at") or 0),
        "last_seen_at": float(row.get("last_seen_at") or 0),
        "updated_at": float(row.get("updated_at") or 0),
        "verdict": None,
    }
    if verdict:
        view["verdict"] = dict(verdict)
        view["rating"] = verdict.get("confidence")
        view["reason"] = verdict.get("reasoning", "") or ""
        view["ai_comment"] = verdict.get("reasoning", "") or ""
        view["stage"] = verdict.get("verdict", "") or ""
    return view


def user_action_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    """One of the user's actions, as the refinement service wrote it."""
    return {
        "id": row.get("id"),
        "listing_id": row.get("listing_id"),
        "hunt_id": row.get("hunt_id"),
        "action": row.get("action", "") or "",
        "note": row.get("note", "") or "",
        "created_at": float(row.get("created_at") or 0),
        "processed": bool(row.get("processed")),
        "rules_version": int(row.get("rules_version") or 0),
    }


def watch_view(
    row: Mapping[str, Any], listing: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """A followed listing."""
    view = {
        "id": row.get("id"),
        "listing_id": row.get("listing_id"),
        "hunt_id": row.get("hunt_id"),
        "note": row.get("note", "") or "",
        "added_at": float(row.get("added_at") or 0),
        "alert_on_price_drop": bool(row.get("alert_on_price_drop")),
        "alert_on_end": bool(row.get("alert_on_end")),
        "alerted_price_drop_at": row.get("alerted_price_drop_at"),
        "alerted_end_at": row.get("alerted_end_at"),
    }
    if listing is not None:
        view["listing"] = listing_view(listing)
    return view


def hunt_view(
    row: Mapping[str, Any], counts: Optional[Mapping[str, int]] = None
) -> Dict[str, Any]:
    """A hunt, with what it holds."""
    view = {
        "id": row.get("id", "") or "",
        "name": row.get("name", "") or "",
        "description": row.get("description", "") or "",
        "tenant": row.get("tenant", "") or "",
        "item": row.get("item", "") or "",
        "enabled": bool(row.get("enabled")),
        "max_price": row.get("max_price"),
        "max_distance_miles": row.get("max_distance_miles"),
        "home_zip": row.get("home_zip", "") or "",
        "price_currency": row.get("price_currency", "USD") or "USD",
        "threshold": row.get("threshold", "INTEREST") or "INTEREST",
        "created_at": float(row.get("created_at") or 0),
        "updated_at": float(row.get("updated_at") or 0),
        "counts": dict(counts or {"active": 0, "interest": 0, "watch": 0}),
    }
    return view


def source_view(
    row: Mapping[str, Any], health: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """A source, with the state of its health."""
    view: Dict[str, Any] = {
        "id": row.get("id", "") or "",
        "enabled": bool(row.get("enabled")),
        "legal_gate": row.get("legal_gate", "") or "",
        "access_gate": row.get("access_gate", "") or "",
        "risk_note": row.get("risk_note", "") or "",
        "crawl_delay": row.get("crawl_delay"),
        "cadence_seconds": row.get("cadence_seconds"),
        "priority": int(row.get("priority") or 50),
        "last_error": row.get("last_error", "") or "",
        "last_ok_at": row.get("last_ok_at"),
        "created_at": float(row.get("created_at") or 0),
        "updated_at": float(row.get("updated_at") or 0),
    }
    view["health"] = health_view(health) if health else {}
    return view


def health_view(row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """The state of a source."""
    if not row:
        return {
            "state": "unknown",
            "session_valid": None,
            "message": "",
            "consecutive_failures": 0,
            "last_success_at": None,
            "last_attempt_at": None,
        }
    return {
        "state": row.get("state", "unknown") or "unknown",
        "session_valid": (
            None if row.get("session_valid") is None else bool(row.get("session_valid"))
        ),
        "session_checked_at": row.get("session_checked_at"),
        "message": row.get("message", "") or "",
        "consecutive_failures": int(row.get("consecutive_failures") or 0),
        "last_success_at": row.get("last_success_at"),
        "last_attempt_at": row.get("last_attempt_at"),
    }


def run_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    """One run of one source."""
    return {
        "id": row.get("id"),
        "hunt_id": row.get("hunt_id"),
        "source_id": row.get("source_id", "") or "",
        "search_id": row.get("search_id", "") or "",
        "run_token": row.get("run_token", "") or "",
        "started_at": float(row.get("started_at") or 0),
        "finished_at": row.get("finished_at"),
        "status": row.get("status", "running") or "running",
        "listings_seen": int(row.get("listings_seen") or 0),
        "listings_new": int(row.get("listings_new") or 0),
        "listings_filtered": int(row.get("listings_filtered") or 0),
        "ai_calls": int(row.get("ai_calls") or 0),
        "tokens_in": int(row.get("tokens_in") or 0),
        "tokens_out": int(row.get("tokens_out") or 0),
        "cost_usd": float(row.get("cost_usd") or 0),
        "error_kind": row.get("error_kind", "") or "",
        "error_detail": row.get("error_detail", "") or "",
    }


def rule_version_view(row: Mapping[str, Any], *, with_content: bool = False) -> Dict[str, Any]:
    """One version of the taste rules."""
    view = {
        "version": int(row.get("version") or 0),
        "hunt_id": row.get("hunt_id"),
        "change_summary": row.get("change_summary", "") or "",
        "source": row.get("source", "human") or "human",
        "created_at": float(row.get("created_at") or 0),
    }
    if with_content:
        view["content"] = row.get("content", "") or ""
    return view


def pending_change_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    """A change of the rules the refinement service proposes."""
    return {
        "id": row.get("id"),
        "hunt_id": row.get("hunt_id"),
        "proposed_yaml": row.get("proposed_yaml", "") or "",
        "diff_summary": row.get("diff_summary", "") or "",
        "affected_listings": int(row.get("affected_listings") or 0),
        "status": row.get("status", "pending") or "pending",
        "created_at": float(row.get("created_at") or 0),
        "applied_at": row.get("applied_at"),
    }


def verdict_view(row: Mapping[str, Any]) -> Dict[str, Any]:
    """A verdict about a listing."""
    return {
        "id": row.get("id"),
        "listing_id": row.get("listing_id"),
        "hunt_id": row.get("hunt_id"),
        "verdict": row.get("verdict", "") or "",
        "confidence": row.get("confidence"),
        "reasoning": row.get("reasoning", "") or "",
        "rules_version": int(row.get("rules_version") or 0),
        "model": row.get("model", "") or "",
        "evaluator": row.get("evaluator", "") or "",
        "tokens_in": int(row.get("tokens_in") or 0),
        "tokens_out": int(row.get("tokens_out") or 0),
        "cost_usd": float(row.get("cost_usd") or 0),
        "created_at": float(row.get("created_at") or 0),
    }


def items(items: Sequence[Mapping[str, Any]], key: str) -> List[Dict[str, Any]]:
    """A list of rows, under one key."""
    return [dict(item) for item in items]
