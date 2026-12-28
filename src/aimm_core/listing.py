import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Type

from .utils import CacheType, hash_dict

if TYPE_CHECKING:
    from .store import StoreScope

# when the details were cached, kept with them
CACHED_AT = "_cached_at"

# the first number of a displayed price: "$1,250.00", "350 USD", "USD 12.5", "$100 - $200"
_PRICE_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?|\.\d+")


def parse_price(text: str) -> float | None:
    """The number in a displayed price (the first, of a range), 0 for "Free", None if none."""
    text = (text or "").strip()
    if not text:
        return None
    if text.lower() == "free":
        return 0.0
    found = _PRICE_NUMBER.search(text)
    if found is None:
        return None
    try:
        return float(found.group().replace(",", ""))
    except ValueError:
        return None


def _number(value: Any) -> float | None:
    """``value`` as a float if it is a number (a bool is not one)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def url_identity(market_type: str, url: str) -> str:
    """The URL as the key of a listing of that marketplace.

    A listing's key is its URL without the query: the same page found through different
    searches is the same listing. A marketplace whose listing identity lives in the query
    (PublicSurplus: ``/sms/auction/view?auc=4151430``) says so with
    ``url_identity_in_query``, and its URL keeps the query, because two listings of such
    a site share the path.
    """
    from .marketplaces import supported_marketplaces

    cls = supported_marketplaces.get(market_type)
    if cls is not None and getattr(cls, "url_identity_in_query", False):
        return url
    return url.split("?")[0]


@dataclass
class Listing:
    marketplace: str
    name: str
    # unique identification
    id: str
    title: str
    image: str
    price: str
    post_url: str
    location: str
    seller: str
    condition: str
    description: str
    # the seller's id on the marketplace, and what aimm learned about them: a summary and
    # warning signs (see seller.py). Not part of the hash: they do not change the listing.
    seller_id: str = ""
    seller_info: Dict[str, Any] = field(default_factory=dict)
    # whether the page was read for seller information (an unavailable seller panel too)
    seller_parsed: bool = False
    # when it was posted (ISO 8601) and how it is delivered (the marketplace's own terms),
    # where the marketplace says; "" otherwise. Not part of the hash.
    post_date: str = ""
    delivery: str = ""
    # the URLs of the listing's photos, where the marketplace gives them (``image`` is the main
    # one, and may or may not be among them). Not part of the hash.
    images: List[str] = field(default_factory=list)
    # source-specific data that has no field of its own (an auction's end time, current bid and
    # bid count, a lot number, a pickup address, a distance in miles...), as JSON-compatible
    # values. A marketplace fills it in; nothing in the core reads a particular key. Not part
    # of the hash: it changes (a bid arrives) without the listing being a different one.
    extras: Dict[str, Any] = field(default_factory=dict)

    @property
    def price_value(self: "Listing") -> float | None:
        """The price as a number, None where there is none.

        What the marketplace gave in ``extras["price_value"]``, else the number read from the
        displayed price. Not zero when unknown: an unknown price must not pass for a free one.
        """
        given = _number(self.extras.get("price_value"))
        return given if given is not None else parse_price(self.price)

    @property
    def distance_miles(self: "Listing") -> float | None:
        """How far it is, in miles, where the marketplace worked it out (``extras``)."""
        return _number(self.extras.get("distance_miles"))

    @property
    def seller_state(self: "Listing") -> str:
        """How much is known about the seller: "", "listing" (the listing page) or "profile"."""
        seller = (self.seller_info or {}).get("seller") or {}
        if seller.get("profile_checked"):
            return "profile"
        return "listing" if self.seller_info else ""

    @property
    def content(self: "Listing") -> Tuple[str, str, str]:
        return (self.title, self.description, self.price)

    @property
    def hash(self: "Listing") -> str:
        # without the url (which differs between search pages) and the image
        return hash_dict(
            {
                x: (url_identity(self.marketplace, y) if x == "post_url" else y)
                for x, y in asdict(self).items()
                if x
                not in (
                    "image",
                    "seller_id",
                    "seller_info",
                    "seller_parsed",
                    "post_date",
                    "delivery",
                    "images",
                    "extras",
                )
            }
        )

    @classmethod
    def cache_key(cls: Type["Listing"], post_url: str, market_type: str = "") -> Tuple[str, str]:
        """The key of a listing's details in the store: its URL without the query.

        A marketplace whose listing identity lives in the query (PublicSurplus) keeps it:
        two listings of such a site share the path, and their details are not the same.
        """
        return (CacheType.LISTING_DETAILS.value, url_identity(market_type, post_url))

    @classmethod
    def from_cache(
        cls: Type["Listing"],
        post_url: str,
        store: "StoreScope | None",
        max_age: float | None = None,
        market_type: str = "",
    ) -> Optional["Listing"]:
        """The cached details of a listing, or None (none, older than ``max_age`` seconds).

        Listing details are public: a marketplace keeps them in the shared area
        (``self.store``), where every tenant's search finds them.
        """
        if store is None:
            return None
        value = store.get(cls.cache_key(post_url, market_type))
        if not isinstance(value, dict):
            return None
        cached_at = value.pop(CACHED_AT, None)
        if max_age is not None and (
            not isinstance(cached_at, (int, float)) or store.now() - cached_at > max_age
        ):
            return None
        try:
            # a value that is not a listing's
            return cls(**value)
        except TypeError:
            return None

    @classmethod
    def forget(
        cls: Type["Listing"], post_url: str, store: "StoreScope | None", market_type: str = ""
    ) -> None:
        """Drop the cached details, so that the page is read again."""
        if store is not None:
            store.delete(cls.cache_key(post_url, market_type))

    def to_cache(
        self: "Listing",
        post_url: str,
        store: "StoreScope | None",
        expire: float | None = None,
    ) -> None:
        """Keep the details (for ``expire`` seconds, or until the data policy removes them)."""
        if store is None:
            return
        store.set(
            self.cache_key(post_url, self.marketplace),
            {**asdict(self), CACHED_AT: store.now()},
            expire=expire,
            tag=CacheType.LISTING_DETAILS.value,
            # whose data it is, for its data policy
            owner=self.marketplace,
        )
