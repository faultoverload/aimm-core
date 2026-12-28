"""The stages of the pipeline: what happens to one search, and to each listing it finds.

Each stage is a core function that takes one job from its queue and puts jobs on the next
stage's queue (``Engine.enqueue``); the plugin is called only where noted:

1. ``search`` *(marketplace)*: ``search_pages``, then ``read_search_page`` for each page. A
   page another tenant read moments ago, through an identical marketplace section, is not read
   again (``read_search_page`` below).
2. ``seen``: a listing aimm decided on before updates its last-seen time and price, and stops
   here, unless its price dropped, a reminder is due, or the item changed since.
3. ``quick``: filters on what the search page shows (``Marketplace.exclusion_reason`` without
   the description).
4. ``details`` *(marketplace)*: ``get_listing_details``, from the shared cache if another
   tenant's search read it (``listing_details`` below).
5. ``full``: filters on the description, then the seller (``add_seller_info``, which reads the
   seller's profile at most once a month), then filters on the seller.
6. ``evaluate`` *(AI)*: the item's AI services in order, until one answers; answers are cached
   in the tenant's part of the store.
7. ``decide``: a rating at or above the item's ``rating`` goes on to notification; every
   decision (excluded, rejected or notified) is recorded with its reason.
8. ``notify`` *(channels)*: once a search's other jobs are done, its listings go to the user
   in one message (one per marketplace that is displayed separately). ``decide`` keeps each
   listing for the message in the tenant's store, and queues one job per search.

Timers start the other jobs: ``digest`` (the user's daily digest), ``status`` (whether notified
listings sold) and ``clean`` (the cache cleaner, under each marketplace's data policy).

A stage raises ``Postpone`` to try a job again later without counting a failure; any other
exception counts as a failed attempt (``Engine.process``).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, Iterable, List, Tuple

from ..ai import AIResponse
from ..batch import INTEREST, MAYBE, SKIP, BatchVerdict
from ..digest import pending_digest_windows, send_due_digest
from ..estate_hunter.records import SourceHealthState
from ..estate_hunter.retention import clean_store
from ..evaluations import (
    ENDED,
    EXCLUDED,
    NOTIFIED,
    PENDING,
    REJECTED,
    SOLD,
    EvaluationRecord,
    get_evaluation,
    iter_evaluations,
    record_evaluation,
    record_seen,
    update_evaluation,
)
from ..listing import Listing, parse_price, url_identity
from ..marketplaces import supported_marketplaces
from ..marketplaces.base import (
    AI_FAILURE_NOTIFY_NONE,
    AI_FAILURE_POLICIES,
    AI_FAILURE_QUEUE,
    DEFAULT_AI_FAILURE_POLICY,
    DEFAULT_RATING,
    DataPolicy,
    ItemConfig,
    Marketplace,
    MarketplaceConfig,
    SearchPage,
    resolve_option,
)
from ..notification import NotificationStatus
from ..store import FAILED, SHARED, QueueEntry
from ..user import User, price_dropped
from ..utils import CounterItem, hilight
from .products import EXCLUDED as VERDICT_EXCLUDED
from .products import PENDING as VERDICT_PENDING
from .products import verdict_of_score
from .providers import Handle
from .runs import RunTracker

if TYPE_CHECKING:
    from .engine import Engine
    from .tenant import Tenant

__all__ = [
    "STAGES",
    "UPSTREAM",
    "CheckResult",
    "Postpone",
    "check_listing",
    "check_status",
    "status_candidates",
]

# the stages a search's listings go through before notification
UPSTREAM = ("search", "seen", "quick", "details", "full", "evaluate", "evaluate_batch", "decide")

# before a digest, the pages of listings notified this recently are opened again to see whether
# they sold, at most this many per item, and not again within STATUS_RECHECK_AFTER
STATUS_LOOKBACK = 7 * 24 * 60 * 60
STATUS_RECHECK_AFTER = 20 * 60 * 60
STATUS_MAX_PER_ITEM = 10

# how long a listing waits in the store for its message, at most
PENDING_NOTIFY_SECONDS = 7 * 24 * 60 * 60

# what details a listing page adds to what the search page showed (title, price and so on
# are kept from the search page, which aimm trusts more)
DETAIL_FIELDS = (
    "condition",
    "seller",
    "description",
    "seller_id",
    "seller_info",
    "post_date",
    "delivery",
)


class Postpone(Exception):  # noqa: N818 (not an error: a job that waits)
    """Try the job again in ``delay`` seconds, without counting a failure."""

    def __init__(self: "Postpone", delay: float) -> None:
        super().__init__(f"postponed by {delay} seconds")
        self.delay = delay


def policy_of(market_type: str) -> DataPolicy:
    """The data policy of a marketplace type (a neutral one if it is not installed)."""
    cls = supported_marketplaces.get(market_type)
    return cls.data_policy() if cls is not None else DataPolicy()


def clean_url(url: str, market_type: str = "") -> str:
    """The URL as the key of a listing.

    Without the query, unless the marketplace says its listing identity lives there.
    """
    return url_identity(market_type, url)


# --- plugin calls the tenants share --------------------------------------------------------------


async def _shared_call(
    engine: "Engine", key: Tuple[str, ...], make: Callable[[], Awaitable[Any]]
) -> Any:
    """Run ``make`` once for every caller that asks for the same key at the same time."""
    running = engine.inflight.get(key)
    if running is not None:
        return await asyncio.shield(running)
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    engine.inflight[key] = future
    try:
        value = await make()
    except asyncio.CancelledError:
        future.cancel()
        raise
    except BaseException as e:
        future.set_exception(e)
        # nobody else may be waiting: do not warn that the exception was not retrieved
        future.add_done_callback(lambda f: f.exception())
        raise
    finally:
        engine.inflight.pop(key, None)
    future.set_result(value)
    return value


def _spend(engine: "Engine", handle: Handle, market_type: str, calls: int = 1) -> None:
    quota = engine.quota_of(handle)
    if quota is not None and calls:
        engine.quotas.spend(quota, market_type, engine.clock.time(), calls)


async def read_search_page(
    engine: "Engine", handle: Handle, market_type: str, page: SearchPage
) -> List[Listing]:
    """The listings of a search page, read once for identical searches of several tenants.

    Identical: the same marketplace section (``Handle.key``) and the same page URL. A page read
    in the last ``EngineOptions.search_reuse`` seconds is taken from the shared area.
    """
    key = ("search-results", handle.key, page.url)
    cached = engine.store.shared.get(key)
    if isinstance(cached, list):
        return [Listing(**x) for x in cached]
    instance: Marketplace = handle.instance

    def read() -> List[Dict[str, Any]]:
        listings = instance.read_search_page(page)
        time.sleep(instance.search_page_delay)
        return [asdict(x) for x in listings]

    async def make() -> List[Dict[str, Any]]:
        values = await handle.call(read)
        _spend(engine, handle, market_type)
        if engine.options.search_reuse > 0:
            engine.store.shared.set(
                key,
                values,
                expire=engine.options.search_reuse,
                tag="search-results",
                owner=market_type,
            )
        return values

    return [Listing(**x) for x in await _shared_call(engine, key, make)]


async def listing_details(
    engine: "Engine",
    handle: Handle,
    market_type: str,
    listing: Listing,
    item_config: ItemConfig,
) -> Tuple[Listing, bool]:
    """A listing's details, and whether they came from a cache, read once for every tenant.

    Details are kept in the shared area for the marketplace's ``retention``, and read again once
    older than its ``max_age``.
    """
    policy = policy_of(market_type)
    cached = Listing.from_cache(
        listing.post_url, engine.store.shared, max_age=policy.max_age, market_type=market_type
    )
    if cached is not None:
        return cached, True
    instance: Marketplace = handle.instance

    def read() -> Tuple[Listing, bool]:
        details, from_cache = instance.get_listing_details(
            listing.post_url, item_config, price=listing.price, title=listing.title
        )
        if not from_cache:
            time.sleep(instance.listing_page_delay)
        return details, from_cache

    async def make() -> Tuple[Listing, bool]:
        details, from_cache = await handle.call(read)
        if not from_cache:
            _spend(engine, handle, market_type)
        details.to_cache(listing.post_url, engine.store.shared, expire=policy.retention)
        return details, from_cache

    details, from_cache = await _shared_call(
        engine, ("details", market_type, clean_url(listing.post_url, market_type)), make
    )
    return Listing(**asdict(details)), from_cache


# --- the stages ----------------------------------------------------------------------------------


def _listing_job(entry: QueueEntry, listing: Listing, **values: Any) -> Dict[str, Any]:
    """The payload of the next job about a listing: this one's, with the listing as it is now."""
    return {**entry.payload, "listing": asdict(listing), **values}


def _job(
    tenant: "Tenant", entry: QueueEntry
) -> Tuple[Listing, ItemConfig, MarketplaceConfig, Handle] | None:
    """The listing of a job, the item and marketplace it was found for, and the marketplace.

    None if the config no longer has the item in the marketplace.
    """
    target = tenant.target(entry.payload["item"], entry.payload["marketplace"])
    if target is None:
        return None
    item_config, marketplace_config, handle = target
    listing = Listing(**entry.payload["listing"])
    listing.name = item_config.name
    return listing, item_config, marketplace_config, handle


def notified_record(
    tenant: "Tenant", listing: Listing, item_config: ItemConfig
) -> EvaluationRecord | None:
    """The record of the listing's notification for the item; None if it was never notified."""
    record = get_evaluation(tenant.store, listing.marketplace, listing.id, item_config.name)
    return record if record is not None and record.stage == NOTIFIED else None


def recipients(
    tenant: "Tenant", item_config: ItemConfig, marketplace_config: MarketplaceConfig
) -> List[User]:
    """The users the item's matches can reach: enabled, with a channel to send through."""
    return [
        User(user, tenant.logger, tenant.store, account=tenant.name)
        for user in tenant.users_for(item_config, marketplace_config)
        if user.enabled is not False and user.channels()
    ]


def exclude(tenant: "Tenant", listing: Listing, item_config: ItemConfig, reason: str) -> None:
    """Record that a listing is excluded before the AI, and count it.

    A listing already notified keeps that on record.
    """
    if notified_record(tenant, listing, item_config) is not None:
        return
    tenant.counter.increment(CounterItem.EXCLUDED_LISTING, item_config.name)
    record_evaluation(
        tenant.store,
        EvaluationRecord.from_listing(
            listing, item=item_config.name, stage=EXCLUDED, reason=reason, now=tenant.store.now()
        ),
        days=tenant.days,
    )


async def search(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Read the search pages of an item, and queue each listing found once."""
    target = tenant.target(entry.payload["item"], entry.payload["marketplace"])
    if target is None:
        return
    item_config, marketplace_config, handle = target
    instance: Marketplace = handle.instance
    market_type = str(marketplace_config.market_type)
    quota = engine.quota_of(handle)
    if quota is not None and engine.quotas.exhausted(quota, market_type, engine.clock.time()):
        tenant.logger.info(
            f"""{hilight("[Search]", "fail")} The {market_type} quota is used up: {item_config.name} is searched when it is renewed."""
        )
        return
    # the first search of an item may use a lower rating (rating = [first, later])
    searches = f"searches/{item_config.name}/{marketplace_config.name}"
    count = int(tenant.store.state_get(searches, 0))
    tenant.store.state_set(searches, count + 1)
    # what a marketplace reads for its options with a first and a later value: this search
    # counts itself
    item_config.searched_count = count + 1

    def pages() -> List[SearchPage]:
        instance.prepare_search()
        return instance.search_pages(item_config)

    found = set()
    new = 0
    # the run of this search: what it saw and what it costs
    run_of(engine, tenant, entry).start(source_id=market_type, search_id=marketplace_config.name)
    # the health of the source: it starts as working, and a page that fails says why
    _source_health(engine, tenant).source_ok(market_type)
    failed = False
    try:
        search_pages = await handle.call(pages)
    except Exception:
        # the search failed before it read a page: the run ends here, and the job is retried
        # under a run of its own
        run_of(engine, tenant, entry).finish(status="failed", error_kind="search_pages")
        raise
    for page in search_pages:
        if engine.is_paused(tenant):
            run_of(engine, tenant, entry).finish(status="partial", error_kind="paused")
            return
        tenant.logger.info(
            f"""{hilight("[Search]", "info")} Searching {marketplace_config.name} for """
            f"""{hilight(item_config.name)} from {hilight(page.city_name or page.city)}"""
            + (f" with radius={page.radius}" if page.radius else " with default radius")
        )
        try:
            listings = await read_search_page(engine, handle, market_type, page)
        except Exception as e:
            tenant.logger.error(
                f"""{hilight("[Search]", "fail")} Failed to search {page.phrase} from {page.city}: {e}"""
            )
            # the source says what state it is in by the error it raises; anything else
            # is a bug, and a bug leaves the source degraded
            _source_health(engine, tenant).source_failed(
                market_type, _health_state_of(e), message=str(e)
            )
            failed = True
            continue
        if not listings:
            tenant.logger.warning(
                f"""{hilight("[Search]", "fail")} No search results for {page.phrase} from {page.city}"""
            )
        tenant.counter.increment(CounterItem.SEARCH_PERFORMED, item_config.name)
        for listing in listings:
            # a listing may show up for several phrases and places
            url = clean_url(listing.post_url, market_type)
            if url in found:
                continue
            found.add(url)
            tenant.counter.increment(CounterItem.LISTING_EXAMINED, item_config.name)
            listing.name = item_config.name
            # the listing is a product listing from the moment it is seen: the API shows it
            # whatever the pipeline decides about it
            if record_listing(engine, tenant, listing, url):
                new += 1
            engine.enqueue(
                "seen", tenant, _listing_job(entry, listing, first=count == 0), run=entry.run
            )
    if not failed:
        # every page was read: the source works
        _source_health(engine, tenant).source_ok(market_type)
    # the run of this search: the listings it saw, and whether it found anything new
    run_of(engine, tenant, entry).add_listings(seen=len(found), new=new)
    # a search that queued nothing is over; one that queued work is over when that work is
    _finish_run_if_done(engine, tenant, entry)


def _source_health(engine: "Engine", tenant: "Tenant") -> Any:
    """The records of the engine, or a stand-in that writes nothing.

    A store without the product tables has no records; the search goes on and simply
    keeps no health.
    """
    records = engine.records
    if records is None:
        return _NO_RECORDS
    return records


class _NoRecords:
    """The records of a store that has none: every write is a no-op."""

    def source_ok(self, source_id: str, **kwargs: Any) -> None:
        """The source worked (nothing to write)."""

    def source_failed(self, source_id: str, *args: Any, **kwargs: Any) -> None:
        """The source did not work (nothing to write)."""

    def source_disabled(self, source_id: str, **kwargs: Any) -> None:
        """The source is switched off (nothing to write)."""


_NO_RECORDS = _NoRecords()


# --- the product tables ------------------------------------------------------------------------
# What the engine sees and decides is written into the product tables (``listings`` and
# ``verdicts``), where the API and the viewer read it. Every write is best effort.


def record_listing(engine: "Engine", tenant: "Tenant", listing: Listing, url: str = "") -> bool:
    """Upsert a listing the engine saw into the product table; whether it was new."""
    records = engine.records
    if records is None:
        return False
    market_type = listing.marketplace
    row = records.products.record_listing(
        listing,
        url or clean_url(listing.post_url, market_type),
        hunt_id=tenant.name,
        now=tenant.store.now(),
    )
    return bool(row and row.get("is_new"))


def record_verdict(
    engine: "Engine",
    tenant: "Tenant",
    listing: Listing,
    verdict: str,
    *,
    reasoning: str = "",
    confidence: float | None = None,
    model: str = "",
    evaluator: str = "",
) -> None:
    """Write what was decided about a listing into the product table."""
    records = engine.records
    if records is None:
        return
    records.products.record_verdict(
        listing,
        verdict,
        hunt_id=tenant.name,
        reasoning=reasoning,
        confidence=confidence,
        model=model,
        evaluator=evaluator,
    )


def drop(
    engine: "Engine",
    tenant: "Tenant",
    entry: QueueEntry,
    listing: Listing,
    item_config: ItemConfig,
    reason: str,
) -> None:
    """A listing dropped before the AI: aimm's record, the verdict EXCLUDED and the count."""
    if notified_record(tenant, listing, item_config) is None:
        record_verdict(
            engine, tenant, listing, VERDICT_EXCLUDED, reasoning=reason, evaluator="prefilter"
        )
        run_of(engine, tenant, entry).add_listings(filtered=1)
    exclude(tenant, listing, item_config, reason)


def _health_state_of(error: Exception) -> str:
    """The health state an error means.

    A collector says which state it is in by the error it raises: the error names a
    ``state`` (``login_required``, ``markup_changed``, ``blocked``, ``disabled``,
    ``rate_limited``, ``network_error``). An error that names no state is a bug, and a
    bug leaves the source degraded.
    """
    state = getattr(error, "state", None)
    if isinstance(state, str) and SourceHealthState.is_valid(state):
        return state
    return SourceHealthState.DEGRADED


def reconsider(
    tenant: "Tenant",
    record: EvaluationRecord,
    listing: Listing,
    item_config: ItemConfig,
    marketplace_config: MarketplaceConfig,
    now: float,
) -> bool:
    """Whether a listing aimm decided on before is decided on again.

    When the item changed since the decision (and it was not notified), the listing's price
    dropped just now, or it was notified and a user has yet to receive it (a failed delivery,
    a new user) or is due a reminder.
    """
    # decided again under a changed config, unless already notified (not sent twice, and the
    # notification stays on record)
    if record.stage != NOTIFIED and record.time < float(
        tenant.store.state_get(f"changed/{record.item}", 0)
    ):
        return True
    if (
        record.previous_price
        and record.price_changed >= now
        and price_dropped(record.previous_price, record.price)
    ):
        return True
    if record.stage != NOTIFIED:
        return False
    due = (
        NotificationStatus.NOT_NOTIFIED,
        NotificationStatus.EXPIRED,
        NotificationStatus.LISTING_DISCOUNTED,
    )
    return any(
        user.notification_status(listing, compare_hash=False) in due
        for user in recipients(tenant, item_config, marketplace_config)
    )


async def seen(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Update a listing aimm decided on before; it stops here unless it is reconsidered."""
    job = _job(tenant, entry)
    if job is None:
        return
    listing, item_config, marketplace_config, _ = job
    now = tenant.store.now()
    record = record_seen(
        tenant.store,
        listing.marketplace,
        listing.id,
        item_config.name,
        listing.price,
        now=now,
        days=tenant.days,
    )
    if record is not None and not reconsider(
        tenant, record, listing, item_config, marketplace_config, now
    ):
        tenant.logger.debug(
            f"""{hilight("[Skip]", "info")} {hilight(listing.title)} was {record.stage} before."""
        )
        return
    engine.enqueue("quick", tenant, entry.payload, run=entry.run)


async def quick(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Filter on what the search page shows: title keywords, area, sellers."""
    job = _job(tenant, entry)
    if job is None:
        return
    listing, item_config, _, handle = job
    reason = handle.instance.exclusion_reason(listing, item_config, description_available=False)
    if reason is not None:
        drop(engine, tenant, entry, listing, item_config, reason)
        return
    engine.enqueue("details", tenant, entry.payload, run=entry.run)


async def details(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Read the listing's page (or the shared cache) for its description and seller."""
    job = _job(tenant, entry)
    if job is None:
        return
    listing, item_config, marketplace_config, handle = job
    try:
        found, _ = await listing_details(
            engine, handle, str(marketplace_config.market_type), listing, item_config
        )
    except Exception as e:
        tenant.logger.error(
            f"""{hilight("[Retrieve]", "fail")} Failed to get item details of {listing.post_url}: {e}"""
        )
        return
    for name in DETAIL_FIELDS:
        setattr(listing, name, getattr(found, name))
    # the page's description, seller and photos reach the product listing
    record_listing(engine, tenant, listing)
    tenant.logger.debug(
        f"""{hilight("[Retrieve]", "succ")} New item "{listing.title}" from {listing.post_url} is sold by "{listing.seller}" and with description "{listing.description[:100]}..." """
    )
    if not listing.description.strip() and item_config.keywords:
        tenant.logger.debug(
            f"""{hilight("[Error]", "fail")} Failed to extract description for {hilight(listing.title)} at {listing.post_url}. Keyword filtering will only apply to title."""
        )
    engine.enqueue("full", tenant, _listing_job(entry, listing), run=entry.run)


async def full(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Filter on the description, complete the seller's information, filter on the seller."""
    job = _job(tenant, entry)
    if job is None:
        return
    listing, item_config, marketplace_config, handle = job
    instance: Marketplace = handle.instance
    reason = instance.exclusion_reason(listing, item_config)
    if reason is None:
        if await handle.call(instance.add_seller_info, listing, item_config):
            _spend(engine, handle, str(marketplace_config.market_type))
        # the cached or profile rating may exclude the seller (seller_min_rating)
        reason = instance.exclusion_reason(listing, item_config)
    if reason is not None:
        drop(engine, tenant, entry, listing, item_config, reason)
        return
    # the batched evaluator: it decides whether the listings of the run are asked about
    # together or one by one
    engine.enqueue("evaluate_batch", tenant, _listing_job(entry, listing), run=entry.run)


def log_rating(tenant: "Tenant", listing: Listing, item: str, res: AIResponse) -> None:
    if res.comment == AIResponse.NOT_EVALUATED:
        who = f"{res.name or 'AI'} did not evaluate" if res.name else "No AI available to evaluate"
        tenant.logger.info(f"""{hilight("[AI]", res.style)} {who} {hilight(listing.title)}.""")
        return
    tenant.logger.info(
        f"""{hilight("[AI]", res.style)} {res.name or "AI"} concludes {hilight(f"{res.conclusion} ({res.score}): {res.comment}", res.style)} for listing {hilight(listing.title)}."""
    )


async def rate(
    tenant: "Tenant",
    listing: Listing,
    item_config: ItemConfig,
    marketplace_config: MarketplaceConfig,
) -> AIResponse:
    """The rating of the first of the item's AI services that answers (cached per tenant)."""
    for name, handle in tenant.agents(item_config, marketplace_config):
        try:
            return await handle.call(
                handle.instance.evaluate,
                listing,
                item_config,
                marketplace_config,
                tenant.store,
                tenant.counter,
            )
        except Exception as e:
            tenant.logger.error(
                f"""{hilight("[AI]", "fail")} Failed to get an answer from {name}: {e}"""
            )
    return AIResponse(5, AIResponse.NOT_EVALUATED)


async def rate_with_usage(
    engine: "Engine",
    tenant: "Tenant",
    entry: QueueEntry,
    listing: Listing,
    item_config: ItemConfig,
    marketplace_config: MarketplaceConfig,
) -> AIResponse:
    """The rating of the listing, and what the call that gave it used.

    The tokens the provider reported are added to the run of the search, so that the run
    says what the AI cost.
    """
    for name, handle in tenant.agents(item_config, marketplace_config):
        try:
            res = await handle.call(
                handle.instance.evaluate,
                listing,
                item_config,
                marketplace_config,
                tenant.store,
                tenant.counter,
            )
        except Exception as e:
            tenant.logger.error(
                f"""{hilight("[AI]", "fail")} Failed to get an answer from {name}: {e}"""
            )
            continue
        _record_ai_usage(engine, tenant, entry, handle)
        return res
    return AIResponse(5, AIResponse.NOT_EVALUATED)


# --- the run of a search ---------------------------------------------------------------------------
# The run of a search is the history the card asks for: what the search saw, what the AI
# calls it made cost. The run is started by the search stage and finished when the search
# has no more work to do; every write to it is best effort, so a search never fails
# because of it.


def run_of(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> "RunTracker":
    """The tracker of the run this job belongs to."""
    return RunTracker(engine, tenant).track(entry.run)


def _record_ai_usage(
    engine: "Engine",
    tenant: "Tenant",
    entry: QueueEntry,
    handle: Any,
) -> None:
    """Add what the AI's last call used to the run of the search.

    The provider's own count is used: the number of tokens it reported, not an estimate.
    A service that reports nothing adds nothing.
    """
    usage = getattr(handle.instance, "last_usage", None)
    if not usage:
        return
    try:
        sent, received = usage
    except (TypeError, ValueError):
        return
    run_of(engine, tenant, entry).add_ai_usage(int(sent or 0), int(received or 0))


def _finish_run_if_done(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Finish the run of the search when the search has no more work to do."""
    tracker = run_of(engine, tenant, entry)
    if tracker.run_id() is None:
        return
    if tracker.pending(entry.queue):
        return
    tracker.finish(status="ok")


def finish_when_done(
    engine: "Engine", tenant: "Tenant", entry: QueueEntry, *, in_queue: bool = True
) -> None:
    """After any job of a search: end the run when that was the search's last job.

    The stages end a run in the places they know they are last, but a listing can leave the
    pipeline in many other ways (it was seen before, a page failed, a filter dropped it), and
    a run that waits for a stage that never comes stays ``running`` for ever. The engine
    calls this after every job instead. ``in_queue`` is False for a job that was given up:
    it is no longer counted by the queue.
    """
    if not entry.run or entry.queue not in UPSTREAM:
        return
    tracker = run_of(engine, tenant, entry)
    if tracker.run_id() is None:
        return
    if tracker.pending(entry.queue if in_queue else ""):
        return
    tracker.finish(status="ok")


def ai_failure_policy(item_config: ItemConfig, marketplace_config: MarketplaceConfig) -> str:
    """What aimm does with a listing no AI service could rate.

    The item's policy, else the marketplace's, else aimm's long-standing behaviour
    (notify the listing anyway).
    """
    policy = resolve_option("ai_failure_policy", item_config, marketplace_config)
    return policy if policy in AI_FAILURE_POLICIES else DEFAULT_AI_FAILURE_POLICY


async def evaluate(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Rate the listing with the item's AI services."""
    job = _job(tenant, entry)
    if job is None:
        return
    listing, item_config, marketplace_config, _ = job
    res = await rate_with_usage(engine, tenant, entry, listing, item_config, marketplace_config)
    log_rating(tenant, listing, item_config.name, res)
    if res.comment == AIResponse.NOT_EVALUATED:
        # no AI service answered: the policy decides what happens to the listing
        policy = ai_failure_policy(item_config, marketplace_config)
        if policy == AI_FAILURE_QUEUE:
            # hold the listing until an AI service answers: it is rated again later
            delay = engine.options.ai_failure_retry_delay
            tenant.logger.info(
                f"""{hilight("[AI]", "warn")} No AI answered for {hilight(listing.title)}: """
                f"""it is rated again in {delay:.0f} seconds."""
            )
            engine.enqueue(
                "evaluate",
                tenant,
                entry.payload,
                run=entry.run,
                delay=delay,
                key=f"{entry.payload.get('item')}:{entry.payload.get('marketplace')}:{listing.id}",
            )
            return
        if policy == AI_FAILURE_NOTIFY_NONE:
            # nothing is notified: the listing is recorded as pending, to be rated later
            tenant.logger.info(
                f"""{hilight("[AI]", "warn")} No AI answered for {hilight(listing.title)}: """
                f"""it is not notified."""
            )
            record_evaluation(
                tenant.store,
                EvaluationRecord.from_listing(
                    listing,
                    item=item_config.name,
                    stage=EXCLUDED,
                    reason="no AI service answered",
                    state=PENDING,
                    now=tenant.store.now(),
                ),
                days=tenant.days,
            )
            tenant.counter.increment(CounterItem.EXCLUDED_LISTING, item_config.name)
            record_verdict(
                engine,
                tenant,
                listing,
                VERDICT_PENDING,
                reasoning="no AI service answered",
                evaluator="none",
            )
            _finish_run_if_done(engine, tenant, entry)
            return
    engine.enqueue("decide", tenant, {**entry.payload, "rating": asdict(res)}, run=entry.run)


# --- the batched evaluator -----------------------------------------------------------------------


# what a verdict of a batched evaluation is worth on the scale of 1 to 5 that the rest of
# the pipeline uses. The pipeline knows a rating, not a verdict, so the verdict is read as
# the rating it stands for.
VERDICT_SCORES = {INTEREST: 5, MAYBE: 3, SKIP: 1}


def rating_of(verdict: BatchVerdict) -> AIResponse:
    """The rating a verdict stands for, in the pipeline's own terms.

    The reason the model gave is kept as the comment, so it reaches the log and the
    evaluation record as an ordinary rating's comment does.
    """
    return AIResponse(
        VERDICT_SCORES.get(verdict.verdict, 1),
        verdict.reasoning or verdict.verdict,
        name="AI (batched)",
    )


async def evaluate_batch(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Rate several listings at once: one request for the batch, one verdict each.

    The listings wait for each other in the ``evaluate_batch`` queue. This stage takes up
    to ``batch_size`` of them at once, asks the AI about them in one request, and sends
    each of them on to ``decide`` with its own verdict. A listing the AI did not answer
    for is asked for again, on its own, so that no listing is lost.

    The stage works whatever the AI section says: with ``batch_mode = "per_listing"`` (the
    default) the listings are rated one by one, which is what aimm always did, so a config
    that says nothing keeps working.
    """
    limit = batch_size_of(tenant, entry)
    claimed = engine.store.claim_many(
        entry.queue, limit=limit, lease=engine.options.lease, tenant=entry.tenant
    )
    entries = [entry] + [e for e in claimed if e.id != entry.id]
    groups = _batch_groups(tenant, entries)
    for group in groups:
        await _rate_group(engine, tenant, group)
    # the jobs this stage took are its own now: they are finished here, not by the caller
    for taken in claimed:
        if taken.id != entry.id:
            engine.store.finish(taken.id)


def batch_size_of(tenant: "Tenant", entry: QueueEntry) -> int:
    """How many listings one batch of this job may hold.

    The size belongs to the AI service that answers: it is the one that reads the
    listings. The first service of the item is asked, as the ordinary stages do.
    """
    target = tenant.target(entry.payload.get("item", ""), entry.payload.get("marketplace", ""))
    if target is None:
        return 1
    item_config, marketplace_config, _ = target
    for _, agent in tenant.agents(item_config, marketplace_config):
        config = getattr(agent.instance, "config", None)
        size = getattr(config, "batch_size", None)
        if isinstance(size, int) and size > 0:
            return size
    return 1


def _batched(tenant: "Tenant", entry: QueueEntry) -> bool:
    """Whether the listings of this job are asked about together.

    The AI service that answers says so: it has to support batches, and its section has
    to ask for them. Without that, the listings are rated one by one.

    Whether the service supports batches is the backend's own answer, unless the section
    answers for it (``supports_batch`` in the ``[ai.*]`` section): a section of an
    upstream package cannot change that package, and the hunt says so itself.
    """
    target = tenant.target(entry.payload.get("item", ""), entry.payload.get("marketplace", ""))
    if target is None:
        return False
    item_config, marketplace_config, _ = target
    for _, agent in tenant.agents(item_config, marketplace_config):
        if not _can_batch(agent.instance):
            continue
        mode = getattr(getattr(agent.instance, "config", None), "batch_mode", "per_listing")
        if mode == "batched":
            return True
    return False


def _can_batch(instance: Any) -> bool:
    """Whether an AI service can answer for several listings at once.

    The backend's own method answers, when it has one; a backend of an older aimm-core
    has not, and then the class attribute is the answer.
    """
    can_batch = getattr(instance, "can_batch", None)
    if callable(can_batch):
        return bool(can_batch())
    return bool(getattr(instance, "supports_batch", False))


def _batch_groups(tenant: "Tenant", entries: List[QueueEntry]) -> List[List[QueueEntry]]:
    """The jobs of a batch, grouped by what they have in common.

    Only the listings of the same item in the same marketplace are rated together: they
    share the rubric and the threshold. A job whose config no longer has the item is left
    out (it is dropped, as it is in the ordinary stages).
    """
    groups: Dict[Tuple[str, str], List[QueueEntry]] = {}
    for entry in entries:
        item = entry.payload.get("item", "")
        marketplace = entry.payload.get("marketplace", "")
        if tenant.target(item, marketplace) is None:
            continue
        groups.setdefault((item, marketplace), []).append(entry)
    return list(groups.values())


async def _rate_group(engine: "Engine", tenant: "Tenant", group: List[QueueEntry]) -> None:
    """Rate the listings of one group: one request for the batch, one verdict each."""
    job = _job(tenant, group[0])
    if job is None:
        return
    _, item_config, marketplace_config, _ = job
    listings: List[Listing] = []
    jobs: List[Tuple[QueueEntry, Listing]] = []
    for entry in group:
        found = _job(tenant, entry)
        if found is None:
            continue
        listing = found[0]
        listings.append(listing)
        jobs.append((entry, listing))
    if not listings:
        return
    if not _batched(tenant, group[0]):
        # the AI is asked about one listing at a time: the ordinary stage does that, with
        # the cache and the failure policy of aimm
        for entry, _ in jobs:
            engine.enqueue("evaluate", tenant, entry.payload, run=entry.run)
        return
    verdicts = await _batch_verdicts(
        engine, tenant, group[0], listings, item_config, marketplace_config
    )
    for entry, listing in jobs:
        verdict = verdicts.get(listing.id)
        if verdict is None:
            # the AI said nothing about this listing: it is not decided, and it is not
            # lost either - it is asked for again, on its own, by the ordinary stage
            engine.enqueue("evaluate", tenant, entry.payload, run=entry.run)
            continue
        res = rating_of(verdict)
        log_rating(tenant, listing, item_config.name, res)
        engine.enqueue(
            "decide",
            tenant,
            {**entry.payload, "rating": asdict(res)},
            run=entry.run,
        )


async def _batch_verdicts(
    engine: "Engine",
    tenant: "Tenant",
    entry: QueueEntry,
    listings: List[Listing],
    item_config: ItemConfig,
    marketplace_config: MarketplaceConfig,
) -> Dict[str, BatchVerdict]:
    """What the AI concluded about the listings of a batch, by listing id.

    The first AI service that answers wins, as it does for one listing at a time. A
    service that cannot answer for several listings at once is asked about one listing at
    a time, which is what it has always done.
    """
    for name, agent in tenant.agents(item_config, marketplace_config):
        try:
            found = await agent.call(
                agent.instance.evaluate_batch,
                listings,
                item_config,
                marketplace_config,
                tenant.store,
                tenant.counter,
            )
        except Exception as e:
            tenant.logger.error(
                f"""{hilight("[AI-Error]", "fail")} Failed to get an answer from {name}: {e}"""
            )
            continue
        _record_ai_usage(engine, tenant, entry, agent)
        if found:
            return found
    return {}


def threshold(item_config: ItemConfig, marketplace_config: MarketplaceConfig, first: bool) -> int:
    """The lowest rating notified: the item's first ``rating`` on its first search, then its last."""
    values = resolve_option("rating", item_config, marketplace_config)
    return values[0 if first else -1] if values else DEFAULT_RATING


def _record_rating(engine: "Engine", tenant: "Tenant", listing: Listing, res: AIResponse) -> None:
    """Write the AI's rating of a listing as its verdict (INTEREST / MAYBE / SKIP).

    A listing no AI service rated is PENDING: the answer of "no AI" is not an opinion.
    """
    if res.comment == AIResponse.NOT_EVALUATED:
        record_verdict(
            engine,
            tenant,
            listing,
            VERDICT_PENDING,
            reasoning=res.comment,
            evaluator="none",
        )
        return
    record_verdict(
        engine,
        tenant,
        listing,
        verdict_of_score(res.score),
        reasoning=res.comment,
        confidence=res.score / 5,
        model=res.name,
        evaluator="batched" if "batched" in res.name else "per_listing",
    )


async def decide(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Reject a listing rated below the item's threshold; queue the rest for the user."""
    job = _job(tenant, entry)
    if job is None:
        return
    listing, item_config, marketplace_config, _ = job
    res = AIResponse(**entry.payload["rating"])
    _record_rating(engine, tenant, listing, res)
    acceptable = threshold(item_config, marketplace_config, bool(entry.payload.get("first")))
    sent = notified_record(tenant, listing, item_config)
    if sent is not None and sent.rating is not None:
        # a user yet to receive it is told by the threshold it passed when others were
        if any(
            user.notification_status(listing) == NotificationStatus.NOT_NOTIFIED
            for user in recipients(tenant, item_config, marketplace_config)
        ):
            acceptable = min(acceptable, sent.rating)
    if res.score < acceptable:
        tenant.logger.info(
            f"""{hilight("[Skip]", "fail")} Rating {hilight(f"{res.conclusion} ({res.score})")} for {listing.title} is below threshold {acceptable}."""
        )
        if sent is not None:
            _finish_run_if_done(engine, tenant, entry)
            return
        record_evaluation(
            tenant.store,
            EvaluationRecord.from_listing(
                listing,
                item=item_config.name,
                stage=REJECTED,
                rating=res.score,
                ai_comment=res.comment,
                reason=f"rating {res.score} < {acceptable}: {res.comment}",
                now=tenant.store.now(),
            ),
            days=tenant.days,
        )
        tenant.counter.increment(CounterItem.EXCLUDED_LISTING, item_config.name)
        run_of(engine, tenant, entry).add_listings(filtered=1)
        _finish_run_if_done(engine, tenant, entry)
        return
    if sent is None:
        tenant.counter.increment(CounterItem.NEW_VALIDATED_LISTING, item_config.name)
    if not tenant.users_for(item_config, marketplace_config):
        _finish_run_if_done(engine, tenant, entry)
        return
    group = entry.run
    # the listing waits for its message; one message (job) per search
    tenant.store.set(
        ("pending-notify", group, f"{listing.marketplace}:{listing.id}"),
        {"listing": asdict(listing), "rating": entry.payload["rating"]},
        expire=PENDING_NOTIFY_SECONDS,
        tag="pending-notify",
    )
    engine.enqueue(
        "notify",
        tenant,
        {"item": item_config.name, "marketplace": marketplace_config.name, "group": group},
        run=entry.run,
        key=group,
    )
    # the search is over when its last listing is decided
    _finish_run_if_done(engine, tenant, entry)


def message_groups(
    listings: List[Listing], ratings: List[AIResponse]
) -> List[Tuple[List[Listing], List[AIResponse]]]:
    """The messages to send: the listings of each marketplace displayed separately apart.

    A marketplace with ``display_separately`` has its listings in a message of their own; the
    others share one.
    """
    groups: Dict[str, Tuple[List[Listing], List[AIResponse]]] = {}
    for listing, rating in zip(listings, ratings, strict=True):
        cls = supported_marketplaces.get(listing.marketplace)
        key = listing.marketplace if cls is not None and cls.display_separately else ""
        group = groups.setdefault(key, ([], []))
        group[0].append(listing)
        group[1].append(rating)
    return list(groups.values())


async def notify(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Send a search's listings to the user, once the search's other jobs are done."""
    pending = sum(
        engine.store.queue_count(stage, tenant=tenant.name, run=entry.run) for stage in UPSTREAM
    )
    if pending:
        raise Postpone(engine.options.notify_settle)
    group = entry.payload["group"]
    waiting = [value for _, value in tenant.store.items(("pending-notify", group))]
    await _send(tenant, entry.payload, waiting)
    tenant.store.evict(prefix=("pending-notify", group))


async def _send(tenant: "Tenant", payload: Dict[str, Any], waiting: List[Dict[str, Any]]) -> None:
    target = tenant.target(payload["item"], payload["marketplace"])
    if target is None or not waiting:
        return
    users = tenant.users_for(target[0], target[1])
    if not users:
        return
    item_config = target[0]
    listings: List[Listing] = []
    ratings: List[AIResponse] = []
    for value in waiting:
        listing = Listing(**value["listing"])
        listing.name = item_config.name
        # sellers may repost a listing, under another id or another name
        if any(x.id == listing.id or x.content == listing.content for x in listings):
            tenant.logger.debug(f"Found duplicated result for {listing}")
            continue
        listings.append(listing)
        ratings.append(AIResponse(**value["rating"]))
    for user_config in users:
        user = User(user_config, tenant.logger, tenant.store, account=tenant.name)
        for group, group_ratings in message_groups(listings, ratings):
            await asyncio.to_thread(
                user.notify, group, group_ratings, item_config, days=tenant.days
            )
    tenant.logger.info(
        f"""{hilight("[Search]", "succ")} {hilight(str(len(listings)))} new listing(s) of {item_config.name}."""
    )


# --- jobs of the timers --------------------------------------------------------------------------


def status_candidates(
    records: Iterable[EvaluationRecord], now: float
) -> Dict[str, List[EvaluationRecord]]:
    """The notified listings whose status to check, by marketplace type."""
    by_item: Dict[str, List[EvaluationRecord]] = {}
    for record in records:
        if record.stage != NOTIFIED or record.time < now - STATUS_LOOKBACK:
            continue
        if record.state in (SOLD, ENDED) or record.checked > now - STATUS_RECHECK_AFTER:
            continue
        # an auction that ended (whatever it ended at) will not change any more
        if record.ended_at:
            continue
        by_item.setdefault(record.item, []).append(record)
    picked: Dict[str, List[EvaluationRecord]] = {}
    for item_records in by_item.values():
        item_records.sort(key=lambda r: -r.time)
        for record in item_records[:STATUS_MAX_PER_ITEM]:
            picked.setdefault(record.marketplace, []).append(record)
    return picked


async def check_status(engine: "Engine", tenant: "Tenant", as_of: float | None = None) -> int:
    """Check whether the tenant's recently notified listings sold; the number checked.

    The marketplace sets what it finds on the records (``Marketplace.check_status``), and the
    changes are saved, a change found after ``as_of`` (a digest's cutoff) dated at it. Best
    effort: a failure only means the digest uses the status known so far.
    """
    now = tenant.store.now()
    when = now if as_of is None else min(now, as_of)
    checked = 0
    try:
        candidates = status_candidates(
            iter_evaluations(tenant.store, since=now - STATUS_LOOKBACK, days=tenant.days), now
        )
        for market_type, records in candidates.items():
            handle = tenant.marketplace_for(market_type)
            if handle is None:
                continue
            before = [(r.state, r.price, r.checked, r.final_price, r.ended_at) for r in records]
            read = await handle.call(handle.instance.check_status, records, as_of)
            _spend(engine, handle, market_type, read)
            checked += read
            for record, (state, price, was_checked, final_price, ended_at) in zip(
                records, before, strict=True
            ):
                if (
                    record.state,
                    record.price,
                    record.checked,
                    record.final_price,
                    record.ended_at,
                ) == (
                    state,
                    price,
                    was_checked,
                    final_price,
                    ended_at,
                ):
                    continue
                if record.state in (SOLD, ENDED) and engine.records is not None:
                    # the product listing says it is over too
                    engine.records.products.mark_over(
                        record.marketplace,
                        record.id,
                        record.state,
                        final_price=parse_price(record.final_price),
                        closed_at=record.ended_at or None,
                    )
                update_evaluation(
                    tenant.store,
                    record.marketplace,
                    record.id,
                    record.item,
                    state=record.state,
                    price=record.price,
                    checked=record.checked or now,
                    final_price=record.final_price,
                    ended_at=record.ended_at,
                    now=when,
                    days=tenant.days,
                )
            if read:
                tenant.logger.info(
                    f"""{hilight("[Status]", "succ")} Checked {read} notified {market_type} listing(s)."""
                )
    except Exception as e:
        tenant.logger.warning(
            f"""{hilight("[Status]", "fail")} Could not check the status of notified listings: {e}"""
        )
    return checked


async def status(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    await check_status(engine, tenant)


def summarizer(tenant: "Tenant") -> Callable[[str, str], "str | None"] | None:
    """The digest's AI summaries: from the item's AI services in order (None without any)."""
    if not tenant.ais:
        return None

    def summarize(item_name: str, prompt: str) -> str | None:
        targets = tenant.config.item_targets.get(item_name) or {}
        agents = list(tenant.ais)
        for marketplace, item_config in targets.items():
            marketplace_config = tenant.config.marketplace.get(marketplace)
            if marketplace_config is not None:
                agents = tenant.agents(item_config, marketplace_config)
            break
        for name, handle in agents:
            try:
                return handle.call_sync(handle.instance.summarize, prompt)
            except Exception as e:
                tenant.logger.debug(
                    f"""{hilight("[AI]", "fail")} {name} could not summarize {item_name} for the digest: {e}"""
                )
        return None

    return summarize


def separate_types(tenant: "Tenant") -> List[str]:
    """The tenant's marketplace types whose listings are displayed separately."""
    types = {str(c.market_type) for c in tenant.config.marketplace.values()}
    return sorted(
        t
        for t in types
        if t in supported_marketplaces and supported_marketplaces[t].display_separately
    )


async def digest(engine: "Engine", tenant: "Tenant", entry: QueueEntry) -> None:
    """Send the account's daily digest if it is due, after checking which listings sold."""
    audience = tenant.audience()
    if not audience.channels():
        return
    user_config = audience
    windows = pending_digest_windows(tenant.store, user_config)
    if windows:
        # the check runs just after the cutoff; its findings belong to this digest
        await check_status(engine, tenant, as_of=max(until for _, until in windows))
    await asyncio.to_thread(
        send_due_digest,
        tenant.store,
        user_config,
        tenant.logger,
        None,
        summarizer(tenant),
        tenant.config.item,
        tenant.days,
        separate_types(tenant),
    )


async def clean(engine: "Engine", tenant: "Tenant | None", entry: QueueEntry) -> None:
    """Delete what expired, and what each marketplace's data policy says must go."""
    store = engine.store
    now = engine.clock.time()
    removed = store.expire()
    # jobs given up are kept for a cleaning interval, for inspection
    removed += store.queue_purge(state=FAILED)
    # the estate-hunter product tables live in the same database: their retention runs
    # here too, so that the engine stays the only writer of the file
    removed += await asyncio.to_thread(clean_store, store, now)
    # jobs of tenants the engine no longer has (removed while aimm was stopped); a tenant
    # whose config is broken keeps its jobs for when it is fixed
    known = set(engine.tenants) | set(engine.errors) | {SHARED}
    for name in {e.tenant for e in store.queue_entries()} - known:
        removed += store.queue_purge(name)
    for market_type, cls in supported_marketplaces.items():
        policy = cls.data_policy()
        if policy.retention is not None:
            removed += store.cache_evict(None, owner=market_type, before=now - policy.retention)
            removed += store.evaluation_delete(
                None, marketplace=market_type, before=now - policy.retention
            )
        if policy.delete_when_gone:
            for record in store.evaluation_query(None, marketplace=market_type):
                # a listing that sold or whose auction ended is gone
                if record.get("state") not in (SOLD, ENDED):
                    continue
                removed += store.evaluation_delete(
                    record["tenant"],
                    marketplace=market_type,
                    listing_id=str(record["id"]),
                    item=str(record["item"]),
                )
                store.shared.delete(Listing.cache_key(str(record.get("url") or ""), market_type))
    if removed:
        engine.logger.debug(f"""{hilight("[Clean]", "succ")} Removed {removed} stored entries.""")


StageFunction = Callable[["Engine", Any, QueueEntry], Awaitable[None]]

# each stage's function, by the name of its queue
STAGES: Dict[str, StageFunction] = {
    "search": search,
    "seen": seen,
    "quick": quick,
    "details": details,
    "full": full,
    "evaluate": evaluate,
    "evaluate_batch": evaluate_batch,
    "decide": decide,
    "notify": notify,
    "digest": digest,
    "status": status,
    "clean": clean,
}


# --- aimm check ----------------------------------------------------------------------------------


class CheckResult:
    """What ``aimm check`` found about one listing for one item."""

    def __init__(
        self: "CheckResult",
        listing: Listing,
        item: ItemConfig,
        marketplace: MarketplaceConfig,
        from_cache: bool,
        excluded: str | None,
        rating: AIResponse,
        threshold: int,
    ) -> None:
        self.listing = listing
        self.item = item
        self.marketplace = marketplace
        self.from_cache = from_cache
        # why a search would exclude it before the AI; None if it would not
        self.excluded = excluded
        self.rating = rating
        self.threshold = threshold

    @property
    def decision(self: "CheckResult") -> str:
        """What a search would decide: excluded, rejected or notified."""
        if self.excluded is not None:
            return EXCLUDED
        return REJECTED if self.rating.score < self.threshold else NOTIFIED


async def check_listing(
    engine: "Engine",
    tenant: "Tenant",
    url: str,
    item: str,
    marketplace: str,
    refresh: bool = False,
) -> CheckResult:
    """Run the pipeline for one listing, as a search would, without recording anything.

    ``refresh`` reads the page and the seller's profile again, and asks the AI again, instead of
    using the caches.
    """
    target = tenant.target(item, marketplace)
    if target is None:
        raise ValueError(f"Item {item} is not searched in marketplace {marketplace}.")
    item_config, marketplace_config, handle = target
    market_type = str(marketplace_config.market_type)
    if refresh:
        Listing.forget(url, engine.store.shared, market_type)
    seed = Listing(
        marketplace=market_type,
        name=item,
        id=handle.instance.listing_id(url),
        title="",
        image="",
        price="",
        post_url=url,
        location="",
        seller="",
        condition="",
        description="",
    )
    listing, from_cache = await listing_details(engine, handle, market_type, seed, item_config)
    listing.name = item
    await handle.call(handle.instance.add_seller_info, listing, item_config, refresh)
    excluded = handle.instance.exclusion_reason(listing, item_config)
    if refresh:
        AIResponse.forget(listing, item_config, marketplace_config, tenant.store)
    rating = await rate(tenant, listing, item_config, marketplace_config)
    return CheckResult(
        listing,
        item_config,
        marketplace_config,
        from_cache,
        excluded,
        rating,
        threshold(item_config, marketplace_config, first=False),
    )
