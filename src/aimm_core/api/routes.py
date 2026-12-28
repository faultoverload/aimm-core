"""The routes of the engine's API.

Every route reads or writes the product tables through the repository
(``aimm_core.estate_hunter.repository``). The API never writes SQL of its own and never
defines a schema of its own: the schema belongs to the migrations, and the tables to the
repository.

The routes of A1 section 4.4, and what each of them answers with:

=========================================  ==========================================
Route                                      Answer
=========================================  ==========================================
``GET  /api/v1/health``                    open; the state of the database
``GET  /api/v1/version``                   the API, the engine, the schema, the hunts
``GET  /api/v1/hunts``                     the hunts, with their counts
``POST /api/v1/hunts``                     a new hunt
``GET  /api/v1/hunts/{id}``                one hunt
``GET  /api/v1/listings``                  a page of listings, with the total
``GET  /api/v1/listings/{source}/{id}``    one listing
``POST /api/v1/listings/{source}/{id}/thumbs``    a thumb (interest / skip)
``POST /api/v1/listings/{source}/{id}/watch``     follow a listing
``DELETE /api/v1/listings/{source}/{id}/watch``  stop following it
``POST /api/v1/listings/{source}/{id}/dismiss``   do not show it again
``POST /api/v1/listings/{source}/{id}/note``      a note about it
``GET  /api/v1/watchlist``                 the listings the user follows
``GET  /api/v1/rules``                     the versions of the taste rules
``POST /api/v1/rules``                     a new version (a draft)
``GET  /api/v1/rules/pending``             the changes the refinement service proposes
``POST /api/v1/rules/pending/{id}/approve``  apply a proposed change
``POST /api/v1/rules/pending/{id}/reject``   drop a proposed change
``GET  /api/v1/sources``                   the sources, with their health
``GET  /api/v1/health/sources``            the health of every source
``GET  /api/v1/runs``                      the run history
``GET  /api/v1/runs/{id}``                 one run
``GET  /api/v1/stats/tokens``              what the model cost
``GET  /api/v1/events``                    the run progress, as a stream
=========================================  ==========================================

The listings keep the fields the v2 viewer reads today (see ``reader.py`` of
``faultoverload/estate-hunter``), so that the viewer becomes a client swap: the same JSON,
from a different place.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

from ..estate_hunter.repository import Repository
from . import serializers as views
from .errors import ApiError
from .events import EventBus
from .http import Request, Response, json_response, parse_json_body
from .repository import LockedRepository

__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "Routes"]

# the repository the routes read and write: the real one, or the locked one the API
# serves with (several threads, one connection)
AnyRepository = Union[Repository, LockedRepository]

# how many items a page holds by default, and at most (A1 section 4.4: limit 50, max 500)
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

# what a thumb means: the action the refinement service reads
THUMB_ACTIONS = {
    "up": "interest",
    "down": "skip",
    "maybe": "maybe",
}


def _one(value: Any, default: Any = None) -> Any:
    """The value, or the default when it is None."""
    return default if value is None else value


class Routes:
    """The API's routes, over one repository.

    The repository holds the connection the engine uses (the store's own), so that the
    engine stays the only writer of the file: the API writes through the same connection,
    and reads through it too.
    """

    def __init__(
        self,
        repository: AnyRepository,
        *,
        events: Optional[EventBus] = None,
        now: Callable[[], float] = time.time,
        stream: Optional[Callable[[], Iterable[bytes]]] = None,
    ) -> None:
        self.repo = repository
        # the bus is called ``bus`` and not ``events``: ``events`` is the name of the
        # route below, and the route table holds it
        self.bus = events if events is not None else EventBus()
        self.now = now
        self._stream = stream

    # --- the helpers ------------------------------------------------------------------------

    def _page(self, request: Request) -> Tuple[int, int]:
        """(the limit, the offset) of a page, from the query.

        A limit that is not a number, or is not positive, is the default; a limit above
        the cap is the cap. An offset below zero is zero: a page before the first one is
        the first one.
        """
        limit = request.arg_int("limit", DEFAULT_LIMIT)
        if limit is None or limit <= 0:
            limit = DEFAULT_LIMIT
        limit = min(limit, MAX_LIMIT)
        offset = request.arg_int("offset", 0)
        if offset is None or offset < 0:
            offset = 0
        return limit, offset

    def _listing_or_404(self, source_listing_id: str) -> Dict[str, Any]:
        """The listing with that identity, or the error that says there is none.

        The identity of a listing is ``"<source>:<native-id>"`` (A1 rule 1). The route
        takes it as one part (``/listings/peoples:LOT-4471``), because the native id of a
        source may itself hold a colon.
        """
        row = self.repo.get_listing_by_identity(_source_of(source_listing_id), source_listing_id)
        if row is None:
            raise ApiError("not_found", f"There is no listing {source_listing_id}.")
        return row

    def _listing_view(self, row: Mapping[str, Any]) -> Dict[str, Any]:
        """A listing, with its verdict when it has one."""
        verdict = self.repo.latest_verdict(int(row["id"]))
        return views.listing_view(row, verdict=verdict, now=self.now())

    # --- the health and the version ---------------------------------------------------------

    def health(self, request: Request) -> Response:
        """The state of the engine's database. Open: no token is needed.

        The compose healthcheck hits this endpoint, so it must answer without a secret
        (A1 section 6.4).
        """
        try:
            self.repo.conn.execute("SELECT 1 FROM listings LIMIT 1").fetchall()
            database = "found"
        except sqlite3.Error as e:
            raise ApiError("upstream_unavailable", f"The database cannot be read ({e}).") from e
        return json_response(
            {
                "ok": True,
                "status": "ok",
                "database": database,
                "engine": _engine_version(),
            }
        )

    def version(self, request: Request) -> Response:
        """The API's version, the engine's, the schema's and the hunts."""
        from ..estate_hunter.migrations import current_version

        return json_response(
            {
                "api_version": "v1",
                "engine_version": _engine_version(),
                "schema_version": current_version(self.repo.conn),
                "hunts": [views.hunt_view(hunt) for hunt in self.repo.list_hunts()],
            }
        )

    # --- the hunts --------------------------------------------------------------------------

    def hunts(self, request: Request) -> Response:
        """The hunts, with what they hold."""
        found = []
        for hunt in self.repo.list_hunts():
            view = views.hunt_view(hunt)
            view["counts"] = self._hunt_counts(hunt.get("id", ""))
            found.append(view)
        return json_response({"hunts": found})

    def hunt(self, request: Request, hunt_id: str) -> Response:
        """One hunt."""
        hunt = self.repo.get_hunt(hunt_id)
        if hunt is None:
            raise ApiError("not_found", f"There is no hunt {hunt_id}.")
        view = views.hunt_view(hunt)
        view["counts"] = self._hunt_counts(hunt_id)
        return json_response(view)

    def create_hunt(self, request: Request) -> Response:
        """A new hunt."""
        body, problem = parse_json_body(request)
        if problem:
            raise ApiError("invalid_request", problem)
        hunt_id = str(body.get("id", "")).strip()
        name = str(body.get("name", "")).strip()
        if not hunt_id:
            raise ApiError("invalid_request", "A hunt needs an id.")
        if not name:
            name = hunt_id
        if self.repo.get_hunt(hunt_id) is not None:
            raise ApiError("conflict", f"The hunt {hunt_id} is already there.")
        hunt = self.repo.add_hunt(
            hunt_id,
            name,
            description=str(body.get("description", "")),
            tenant=str(body.get("tenant", "")),
            item=str(body.get("item", "")),
            enabled=bool(body.get("enabled", True)),
            max_price=_one(body.get("max_price")),
            max_distance_miles=_one(body.get("max_distance_miles")),
            home_zip=str(body.get("home_zip", "")),
            price_currency=str(body.get("price_currency", "USD") or "USD"),
            threshold=str(body.get("threshold", "INTEREST") or "INTEREST"),
        )
        return json_response(views.hunt_view(hunt), status=201)

    def _hunt_counts(self, hunt_id: str) -> Dict[str, int]:
        """How many listings a hunt has, in each state the viewer shows."""
        counts = {"active": 0, "interest": 0, "watch": 0}
        if not hunt_id:
            return counts
        for row in self.repo.list_listings(hunt_id=hunt_id):
            if str(row.get("status") or "active") == "active":
                counts["active"] += 1
        watched = {int(w["listing_id"]) for w in self.repo.list_watchlist(hunt_id=hunt_id)}
        for row in self.repo.list_listings(hunt_id=hunt_id):
            if int(row["id"]) in watched:
                counts["watch"] += 1
        for action in self.repo.list_user_actions(hunt_id=hunt_id):
            if action.get("action") == "interest":
                counts["interest"] += 1
        return counts

    # --- the listings -----------------------------------------------------------------------

    def listings(self, request: Request) -> Response:
        """A page of listings, filtered and sorted.

        The filters are the ones of A1 section 4.4: the hunt, the source, the verdict, the
        status, the price, the distance, the text, and whether the ended ones are shown.
        """
        limit, offset = self._page(request)
        source = request.arg("source", "").strip()
        hunt_id = request.arg("hunt_id", "").strip() or None
        status = request.arg("status", "").strip() or None
        verdict = request.arg("verdict", "").strip().upper() or None
        price_min = request.arg_float("price_min")
        price_max = request.arg_float("price_max")
        distance_max = request.arg_float("distance_max")
        query = request.arg("q", "").strip()
        sort = request.arg("sort", "newest").strip() or "newest"
        # "ended=1" shows the auctions that are over; without it they are hidden
        show_ended = request.arg_bool("ended", False)

        rows = self.repo.list_listings(hunt_id=hunt_id, source_id=source or None, status=status)
        rows = [row for row in rows if _is_active(row, self.now()) or show_ended]
        if verdict:
            rows = [row for row in rows if _verdict_of(self.repo, row) == verdict]
        if price_min is not None:
            rows = [row for row in rows if _price_at_least(row, price_min)]
        if price_max is not None:
            rows = [row for row in rows if _price_at_most(row, price_max)]
        if distance_max is not None:
            rows = [
                row
                for row in rows
                if row.get("distance_miles") is not None
                and float(row["distance_miles"]) <= distance_max
            ]
        if query:
            words = query.lower().split()
            rows = [
                row
                for row in rows
                if all(
                    word in f"{row.get('title', '')} {row.get('description', '')}".lower()
                    for word in words
                )
            ]
        rows = _sorted(rows, sort)
        total = len(rows)
        page = rows[offset : offset + limit]
        return json_response(
            {
                "total": total,
                "limit": limit,
                "offset": offset,
                "items": [self._listing_view(row) for row in page],
            }
        )

    def listing(self, request: Request, source_listing_id: str) -> Response:
        """One listing, with its verdict, its actions and the listings of the same item."""
        row = self._listing_or_404(source_listing_id)
        view = self._listing_view(row)
        listing_id = int(row["id"])
        view["verdict"] = views.verdict_view(self.repo.latest_verdict(listing_id) or {})
        view["actions"] = [
            views.user_action_view(action)
            for action in self.repo.list_user_actions()
            if action.get("listing_id") == listing_id
        ]
        view["watch"] = next(
            (
                views.watch_view(watch)
                for watch in self.repo.list_watchlist()
                if watch.get("listing_id") == listing_id
            ),
            None,
        )
        view["duplicates"] = [int(other["id"]) for other in self.repo.duplicates_of(listing_id)]
        return json_response(view)

    # --- what the user does with a listing ---------------------------------------------------

    def thumbs(self, request: Request, source_listing_id: str) -> Response:
        """A thumb: the user says the item is interesting (or not).

        The action is written to ``user_actions``: that table is the refinement service's
        input, and it is never deleted.
        """
        row = self._listing_or_404(source_listing_id)
        body, problem = parse_json_body(request)
        if problem:
            raise ApiError("invalid_request", problem)
        thumb = str(body.get("thumb", "")).strip().lower()
        if thumb not in THUMB_ACTIONS:
            raise ApiError(
                "invalid_request",
                "A thumb is up, down or maybe.",
                {"thumb": thumb},
            )
        action = self.repo.add_user_action(
            hunt_id=row.get("hunt_id"),
            action=THUMB_ACTIONS[thumb],
            listing_id=int(row["id"]),
            note=str(body.get("note", "")),
            rules_version=self.repo.current_rule_version(),
        )
        self.bus.publish_event("user_action", action=action.get("action"))
        return json_response(views.user_action_view(action), status=201)

    def dismiss(self, request: Request, source_listing_id: str) -> Response:
        """Do not show this listing again."""
        row = self._listing_or_404(source_listing_id)
        action = self.repo.add_user_action(
            hunt_id=row.get("hunt_id"),
            action="ignore",
            listing_id=int(row["id"]),
            rules_version=self.repo.current_rule_version(),
        )
        return json_response(views.user_action_view(action), status=201)

    def note(self, request: Request, source_listing_id: str) -> Response:
        """A note about a listing ("call the seller on Tuesday")."""
        row = self._listing_or_404(source_listing_id)
        body, problem = parse_json_body(request)
        if problem:
            raise ApiError("invalid_request", problem)
        note = str(body.get("note", "")).strip()
        if not note:
            raise ApiError("invalid_request", "A note needs a text.")
        action = self.repo.add_user_action(
            hunt_id=row.get("hunt_id"),
            action="note",
            listing_id=int(row["id"]),
            note=note,
            rules_version=self.repo.current_rule_version(),
        )
        return json_response(views.user_action_view(action), status=201)

    def watch(self, request: Request, source_listing_id: str) -> Response:
        """Follow a listing: it is watched for a price drop and for its end."""
        row = self._listing_or_404(source_listing_id)
        body, problem = parse_json_body(request)
        if problem:
            raise ApiError("invalid_request", problem)
        watch = self.repo.watch(
            int(row["id"]),
            hunt_id=row.get("hunt_id"),
            note=str(body.get("note", "")),
            alert_on_price_drop=bool(body.get("alert_on_price_drop", True)),
            alert_on_end=bool(body.get("alert_on_end", True)),
        )
        self.repo.add_user_action(
            hunt_id=row.get("hunt_id"),
            action="watch",
            listing_id=int(row["id"]),
            note=str(body.get("note", "")),
            rules_version=self.repo.current_rule_version(),
        )
        return json_response(views.watch_view(watch), status=201)

    def unwatch(self, request: Request, source_listing_id: str) -> Response:
        """Stop following a listing."""
        row = self._listing_or_404(source_listing_id)
        removed = self.repo.unwatch(int(row["id"]))
        if not removed:
            raise ApiError("not_found", f"The listing {source_listing_id} was not watched.")
        return Response(status=204)

    def watchlist(self, request: Request) -> Response:
        """The listings the user follows."""
        hunt_id = request.arg("hunt_id", "").strip() or None
        limit, offset = self._page(request)
        rows = self.repo.list_watchlist(hunt_id=hunt_id)
        total = len(rows)
        page = rows[offset : offset + limit]
        found = []
        for watch in page:
            listing = self.repo.get_listing(int(watch["listing_id"]))
            found.append(views.watch_view(watch, listing=listing))
        return json_response({"total": total, "limit": limit, "offset": offset, "items": found})

    # --- the rules --------------------------------------------------------------------------

    def rules(self, request: Request) -> Response:
        """The versions of the taste rules, and the current one."""
        hunt_id = request.arg("hunt_id", "").strip() or None
        versions = self.repo.list_rule_versions(hunt_id=hunt_id)
        return json_response(
            {
                "current": self.repo.current_rule_version(),
                "versions": [views.rule_version_view(version) for version in versions],
            }
        )

    def rule_version(self, request: Request, version: str) -> Response:
        """One version of the rules, with its content."""
        try:
            number = int(version)
        except ValueError:
            raise ApiError("invalid_request", f"{version} is not a version number.") from None
        row = self.repo.get_rule_version(number)
        if row is None:
            raise ApiError("not_found", f"There is no version {number} of the rules.")
        return json_response(views.rule_version_view(row, with_content=True))

    def create_rule(self, request: Request) -> Response:
        """A new version of the rules: a draft a human wrote."""
        body, problem = parse_json_body(request)
        if problem:
            raise ApiError("invalid_request", problem)
        content = str(body.get("content", ""))
        if not content.strip():
            raise ApiError("invalid_request", "A version of the rules needs its content.")
        version = self.repo.add_rule_version(
            hunt_id=str(body.get("hunt_id", "")) or None,
            content=content,
            change_summary=str(body.get("change_summary", "")),
            source=str(body.get("source", "human") or "human"),
        )
        return json_response({"version": version}, status=201)

    def pending_rules(self, request: Request) -> Response:
        """The changes of the rules the refinement service proposes."""
        hunt_id = request.arg("hunt_id", "").strip() or None
        status = request.arg("status", "pending").strip() or None
        rows = self.repo.list_pending_changes(hunt_id=hunt_id, status=status)
        return json_response({"proposals": [views.pending_change_view(row) for row in rows]})

    def approve_rule(self, request: Request, change_id: str) -> Response:
        """Apply a proposed change: it becomes a new version of the rules."""
        try:
            number = int(change_id)
        except ValueError:
            raise ApiError("invalid_request", f"{change_id} is not a change number.") from None
        change = next(
            (c for c in self.repo.list_pending_changes() if int(c["id"]) == number), None
        )
        if change is None:
            raise ApiError("not_found", f"There is no change {number}.")
        if not self.repo.apply_pending_change(number):
            raise ApiError("conflict", f"The change {number} is not pending.")
        version = self.repo.add_rule_version(
            hunt_id=change.get("hunt_id"),
            content=str(change.get("proposed_yaml", "")),
            change_summary=str(change.get("diff_summary", "")),
            source="refine",
        )
        return json_response({"version": version})

    def reject_rule(self, request: Request, change_id: str) -> Response:
        """Drop a proposed change."""
        try:
            number = int(change_id)
        except ValueError:
            raise ApiError("invalid_request", f"{change_id} is not a change number.") from None
        if not self.repo.discard_pending_change(number):
            raise ApiError("not_found", f"There is no pending change {number}.")
        return json_response({"status": "discarded"})

    # --- the sources ------------------------------------------------------------------------

    def sources(self, request: Request) -> Response:
        """The sources, with the state of their health.

        The sources are the rows of ``source_health``: a source that has never run is not
        there yet. (The ``sources`` table of A1 section 4.2 - the switches of the gated
        sources - is not part of the product schema yet; see the note in the API doc.)
        """
        found = []
        for health in self.repo.list_source_health():
            found.append(
                {
                    "id": health.get("source_id", ""),
                    "enabled": True,
                    "legal_gate": "",
                    "access_gate": "",
                    "risk_note": "",
                    "crawl_delay": None,
                    "cadence_seconds": None,
                    "priority": 50,
                    "last_error": "",
                    "last_ok_at": health.get("last_success_at"),
                    "health": views.health_view(health),
                }
            )
        return json_response({"sources": found})

    def source_health(self, request: Request) -> Response:
        """The health of every source."""
        return json_response(
            {"sources": [views.health_view(row) for row in self.repo.list_source_health()]}
        )

    # --- the runs ---------------------------------------------------------------------------

    def runs(self, request: Request) -> Response:
        """The run history."""
        hunt_id = request.arg("hunt_id", "").strip() or None
        source_id = request.arg("source_id", "").strip() or None
        status = request.arg("status", "").strip() or None
        since = request.arg_float("since")
        limit, offset = self._page(request)
        rows = self.repo.list_runs(
            hunt_id=hunt_id, source_id=source_id, status=status, since=since
        )
        total = len(rows)
        page = rows[offset : offset + limit]
        return json_response(
            {
                "total": total,
                "limit": limit,
                "offset": offset,
                "runs": [views.run_view(row) for row in page],
            }
        )

    def run(self, request: Request, run_id: str) -> Response:
        """One run."""
        try:
            number = int(run_id)
        except ValueError:
            raise ApiError("invalid_request", f"{run_id} is not a run number.") from None
        row = self.repo.get_run(number)
        if row is None:
            raise ApiError("not_found", f"There is no run {number}.")
        return json_response(views.run_view(row))

    # --- the counters -----------------------------------------------------------------------

    def stats_tokens(self, request: Request) -> Response:
        """What the model cost: the calls, the tokens and the money.

        The counter is the ``runs`` table: every run says how many calls it made and what
        they cost. The totals are over the last ``days`` days, and the days and the
        sources are broken down.
        """
        days = request.arg_int("days", 7) or 7
        days = max(days, 1)
        hunt_id = request.arg("hunt_id", "").strip() or None
        since = self.now() - days * 24 * 3600
        rows = self.repo.list_runs(hunt_id=hunt_id, since=since)
        totals = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        by_day: Dict[str, Dict[str, Any]] = {}
        by_source: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            calls = int(row.get("ai_calls") or 0)
            tokens_in = int(row.get("tokens_in") or 0)
            tokens_out = int(row.get("tokens_out") or 0)
            cost = float(row.get("cost_usd") or 0)
            totals["calls"] += calls
            totals["tokens_in"] += tokens_in
            totals["tokens_out"] += tokens_out
            totals["cost_usd"] = round(totals["cost_usd"] + cost, 6)
            day = _day_of(float(row.get("started_at") or 0))
            entry = by_day.setdefault(
                day,
                {"day": day, "calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0},
            )
            entry["calls"] += calls
            entry["tokens_in"] += tokens_in
            entry["tokens_out"] += tokens_out
            entry["cost_usd"] = round(entry["cost_usd"] + cost, 6)
            source = str(row.get("source_id") or "")
            source_entry = by_source.setdefault(
                source,
                {
                    "source_id": source,
                    "calls": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "cost_usd": 0.0,
                },
            )
            source_entry["calls"] += calls
            source_entry["tokens_in"] += tokens_in
            source_entry["tokens_out"] += tokens_out
            source_entry["cost_usd"] = round(source_entry["cost_usd"] + cost, 6)
        return json_response(
            {
                "days": days,
                "totals": totals,
                "by_day": [by_day[day] for day in sorted(by_day)],
                "by_source": [by_source[name] for name in sorted(by_source)],
            }
        )

    def stats_listings(self, request: Request) -> Response:
        """What the collectors found: how many, and how many were new."""
        hunt_id = request.arg("hunt_id", "").strip() or None
        days = max(request.arg_int("days", 7) or 7, 1)
        since = self.now() - days * 24 * 3600
        rows = self.repo.list_runs(hunt_id=hunt_id, since=since)
        totals = {"seen": 0, "new": 0, "filtered": 0}
        by_source: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            seen = int(row.get("listings_seen") or 0)
            new = int(row.get("listings_new") or 0)
            filtered = int(row.get("listings_filtered") or 0)
            totals["seen"] += seen
            totals["new"] += new
            totals["filtered"] += filtered
            source = str(row.get("source_id") or "")
            entry = by_source.setdefault(
                source,
                {"source_id": source, "seen": 0, "new": 0, "filtered": 0},
            )
            entry["seen"] += seen
            entry["new"] += new
            entry["filtered"] += filtered
        return json_response(
            {
                "days": days,
                "totals": totals,
                "by_source": [by_source[name] for name in sorted(by_source)],
            }
        )

    # --- the events -------------------------------------------------------------------------

    def events(self, request: Request) -> Response:
        """The run progress, as a stream.

        The stream is a ``text/event-stream``: the browser (or the web app) reads it with
        an ``EventSource``. The events are the ones the engine publishes: a run started, a
        run finished, a listing was found, a source went bad.
        """
        if self._stream is None:
            # no stream is wired (the API is used without a server): the recent events are
            # what the caller can have
            recent = self.bus.recent(50)
            body = b"".join(event.sse().encode("utf-8") for event in recent)
            return Response(status=200, body=body, content_type="text/event-stream; charset=utf-8")
        return Response(
            status=200,
            body=b"",
            content_type="text/event-stream; charset=utf-8",
            stream=self._stream,
        )


# --- the helpers outside the class -----------------------------------------------------------


def _source_of(source_listing_id: str) -> str:
    """The source of a listing identity: ``"peoples:LOT-1"`` -> ``"peoples"``."""
    source, _, _ = source_listing_id.partition(":")
    return source


def _is_active(row: Mapping[str, Any], now: float) -> bool:
    """Whether a listing is still going on.

    A listing is over when its auction ended (``end_time``), or when it is marked as
    ended, sold or won. The status column and the end time are two ways of saying the
    same thing, and both are honoured.
    """
    status = str(row.get("status") or "active")
    if status in ("ended", "sold", "won"):
        return False
    end_time = row.get("end_time")
    if end_time is not None and float(end_time) <= now:
        return False
    return True


def _price_of(row: Mapping[str, Any]) -> Optional[float]:
    """The price of a listing, None when it has none."""
    price = row.get("price")
    if price is None:
        return None
    try:
        return float(price)
    except (TypeError, ValueError):
        return None


def _price_at_least(row: Mapping[str, Any], lowest: float) -> bool:
    """Whether a listing costs at least ``lowest``.

    A listing without a price is not under a ceiling either: an unknown price must not
    slip through a filter (A1 rule 2).
    """
    price = _price_of(row)
    return price is not None and price >= lowest


def _price_at_most(row: Mapping[str, Any], highest: float) -> bool:
    """Whether a listing costs at most ``highest``."""
    price = _price_of(row)
    return price is not None and price <= highest


def _verdict_of(repo: AnyRepository, row: Mapping[str, Any]) -> str:
    """The verdict of a listing, "" when it has none."""
    verdict = repo.latest_verdict(int(row["id"]))
    if not verdict:
        return ""
    return str(verdict.get("verdict") or "")


def _sorted(rows: List[Dict[str, Any]], sort: str) -> List[Dict[str, Any]]:
    """The listings, in the order the caller asked for.

    The sorts are the ones the v2 viewer uses: ``newest``, ``ending``, ``price_low`` and
    ``price_high``. A sort nobody knows is the default one.
    """
    if sort == "ending":
        # soonest first; a listing without an end time comes last
        return sorted(
            rows, key=lambda row: (row.get("end_time") is None, row.get("end_time") or 0)
        )
    if sort in ("price_low", "price_high"):
        known = [row for row in rows if _price_of(row) is not None]
        unknown = [row for row in rows if _price_of(row) is None]
        return (
            sorted(
                known,
                key=lambda row: _price_of(row) or 0.0,
                reverse=sort == "price_high",
            )
            + unknown
        )
    if sort in ("-first_seen_at", "oldest"):
        return sorted(rows, key=lambda row: float(row.get("first_seen_at") or 0))
    return sorted(rows, key=lambda row: float(row.get("first_seen_at") or 0), reverse=True)


def _day_of(moment: float) -> str:
    """The day a moment is on, as ``YYYY-MM-DD``."""
    return time.strftime("%Y-%m-%d", time.localtime(moment))


def _engine_version() -> str:
    """The version of the engine, as the package says it."""
    try:
        from importlib.metadata import version

        return version("aimm-core")
    except Exception:
        return "unknown"
