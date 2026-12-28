"""The repository: the engine's writes into the product tables, and its reads back.

Everything that touches the product tables goes through this class: the collectors' results,
the refinement service, the retention cleaner, and the API's reads. It owns the dedup scheme
of A1 section 4.3:

* a listing is identified by its source and its native id (``(source_id, source_listing_id)``);
* its URL is unique per source, without the query string;
* two listings of the same item on two sites share a content hash — the hash *links* them, it
  never suppresses one (first sighting wins).

The repository works on a plain ``sqlite3`` connection: the engine's SQLite store is the one
that holds it, and the API reads through the same file (WAL: one writer, many readers).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..listing import url_identity

__all__ = [
    "LISTING_RETENTION_DAYS",
    "USER_ACTION_RETENTION_DAYS",
    "Repository",
    "content_hash",
    "listing_identity",
    "normalize_url",
]

# how long the listings and their verdicts are kept (the plan locks 90 days)
LISTING_RETENTION_DAYS = 90
# the evaluations are kept for 30 days
EVALUATION_RETENTION_DAYS = 30
# the user actions are never deleted: a correction about taste outlives the listing
USER_ACTION_RETENTION_DAYS: Optional[int] = None
# the rule versions are never deleted either: a proposal was built against one
RULE_RETENTION_DAYS: Optional[int] = None

# the characters that are dropped when the content is normalised
_PUNCTUATION = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    """The text as it is compared: lower case, without punctuation, whitespace collapsed."""
    return _WHITESPACE.sub(" ", _PUNCTUATION.sub("", (text or "").lower())).strip()


def content_hash(title: str, description: str) -> str:
    """The hash of an item's content, for "the same item on two sites" detection.

    The legacy scheme (A1 section 4.3): the normalised title and the normalised first 500
    characters of the description, hashed and cut to 16 characters. It links two listings; it
    never suppresses one.
    """
    normalized = f"{_normalize(title)}|{_normalize(description[:500])}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def normalize_url(url: str, source_id: str = "") -> str:
    """A listing's URL as it is stored.

    Without its query string, unless the source's marketplace says the listing's identity
    lives there (PublicSurplus: ``?auc=4151430``). What a bookmark holds is the URL
    without the query, but a source whose identity is in the query keeps it: two listings
    of such a source share the path.
    """
    return url_identity(source_id, url or "")


def listing_identity(source_id: str, native_id: str) -> str:
    """The stable identity of a listing: ``"<source>:<native-id>"`` (A1 rule 1)."""
    return f"{source_id}:{native_id}"


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def _row(row: sqlite3.Row | None) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def _rows(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [{key: row[key] for key in row.keys()} for row in rows]


class Repository:
    """The product tables, read and written.

    The connection is the engine's own (``aimm_core.store.sqlite``); it is not committed
    after every call, so that a caller may write several rows in one transaction.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # --- hunts -----------------------------------------------------------------------------

    def add_hunt(
        self,
        hunt_id: str,
        name: str,
        *,
        description: str = "",
        tenant: str = "",
        item: str = "",
        enabled: bool = True,
        max_price: float | None = None,
        max_distance_miles: float | None = None,
        home_zip: str = "",
        price_currency: str = "USD",
        threshold: str = "INTEREST",
    ) -> Dict[str, Any]:
        """Add a hunt, or update the one with that id."""
        self.conn.execute(
            """
            INSERT INTO hunts (id, name, description, tenant, item, enabled, max_price,
                               max_distance_miles, home_zip, price_currency, threshold,
                               created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch(), unixepoch())
            ON CONFLICT (id) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                tenant = excluded.tenant,
                item = excluded.item,
                enabled = excluded.enabled,
                max_price = excluded.max_price,
                max_distance_miles = excluded.max_distance_miles,
                home_zip = excluded.home_zip,
                price_currency = excluded.price_currency,
                threshold = excluded.threshold,
                updated_at = unixepoch()
            """,
            (
                hunt_id,
                name,
                description,
                tenant,
                item,
                int(enabled),
                max_price,
                max_distance_miles,
                home_zip,
                price_currency,
                threshold,
            ),
        )
        self.conn.commit()
        hunt = self.get_hunt(hunt_id)
        assert hunt is not None
        return hunt

    def get_hunt(self, hunt_id: str) -> Optional[Dict[str, Any]]:
        """A hunt by its id, None when there is none."""
        row = self.conn.execute("SELECT * FROM hunts WHERE id = ?", (hunt_id,)).fetchone()
        return _row(row)

    def list_hunts(self) -> List[Dict[str, Any]]:
        """Every hunt, by id."""
        rows = self.conn.execute("SELECT * FROM hunts ORDER BY id").fetchall()
        return _rows(rows)

    def set_hunt_enabled(self, hunt_id: str, enabled: bool) -> None:
        """Enable or disable a hunt; a disabled hunt is never searched."""
        self.conn.execute(
            "UPDATE hunts SET enabled = ?, updated_at = unixepoch() WHERE id = ?",
            (int(enabled), hunt_id),
        )
        self.conn.commit()

    # --- listings -------------------------------------------------------------------------

    def upsert_listing(
        self,
        *,
        source_id: str,
        source_listing_id: str,
        url: str,
        title: str = "",
        hunt_id: str | None = None,
        description: str = "",
        price: float | None = None,
        currency: str | None = None,
        original_price: float | None = None,
        bid_count: int | None = None,
        end_time: float | None = None,
        final_price: float | None = None,
        closed_at: float | None = None,
        status: str = "active",
        location_text: str = "",
        pickup_address: str = "",
        city: str = "",
        state: str = "",
        # the column is named "zip"; the parameter may not shadow the builtin
        zip_code: str = "",
        distance_miles: float | None = None,
        seller: str = "",
        seller_id: str = "",
        agency: str = "",
        auction_name: str = "",
        lot_id: str = "",
        images: Sequence[str] | None = None,
        image_alt_text: str = "",
        content_hash: str | None = None,
        raw: Mapping[str, Any] | None = None,
        legacy_item_id: int | None = None,
        first_seen_at: float | None = None,
        last_seen_at: float | None = None,
    ) -> Dict[str, Any]:
        """Write a listing, or update the one that is already there.

        A listing is found by its source and its native id; the URL is the second key. The
        row that is returned says whether it was new (``is_new``).
        """
        url = normalize_url(url, source_id)
        digest = content_hash or content_hash_fn(title, description)
        existing = self.conn.execute(
            "SELECT id FROM listings WHERE source_id = ? AND source_listing_id = ?",
            (source_id, source_listing_id),
        ).fetchone()
        if existing is None:
            # the same URL under another native id is the same listing
            existing = self.conn.execute(
                "SELECT id FROM listings WHERE source_id = ? AND url = ?",
                (source_id, url),
            ).fetchone()
        now = last_seen_at if last_seen_at is not None else None
        if existing is not None:
            listing_id = int(existing["id"])
            self.conn.execute(
                """
                UPDATE listings SET
                    source_listing_id = ?,
                    hunt_id = COALESCE(?, hunt_id),
                    url = ?,
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    description = CASE WHEN ? != '' THEN ? ELSE description END,
                    price = COALESCE(?, price),
                    currency = COALESCE(?, currency),
                    original_price = COALESCE(?, original_price),
                    bid_count = COALESCE(?, bid_count),
                    end_time = COALESCE(?, end_time),
                    final_price = COALESCE(?, final_price),
                    closed_at = COALESCE(?, closed_at),
                    status = ?,
                    location_text = CASE WHEN ? != '' THEN ? ELSE location_text END,
                    pickup_address = CASE WHEN ? != '' THEN ? ELSE pickup_address END,
                    city = CASE WHEN ? != '' THEN ? ELSE city END,
                    state = CASE WHEN ? != '' THEN ? ELSE state END,
                    zip = CASE WHEN ? != '' THEN ? ELSE zip END,
                    distance_miles = COALESCE(?, distance_miles),
                    seller = CASE WHEN ? != '' THEN ? ELSE seller END,
                    seller_id = CASE WHEN ? != '' THEN ? ELSE seller_id END,
                    agency = CASE WHEN ? != '' THEN ? ELSE agency END,
                    auction_name = CASE WHEN ? != '' THEN ? ELSE auction_name END,
                    lot_id = CASE WHEN ? != '' THEN ? ELSE lot_id END,
                    images = ?,
                    image_alt_text = CASE WHEN ? != '' THEN ? ELSE image_alt_text END,
                    content_hash = ?,
                    raw = ?,
                    legacy_item_id = COALESCE(?, legacy_item_id),
                    last_seen_at = COALESCE(?, unixepoch()),
                    updated_at = unixepoch()
                WHERE id = ?
                """,
                (
                    source_listing_id,
                    hunt_id,
                    url,
                    title,
                    title,
                    description,
                    description,
                    price,
                    currency,
                    original_price,
                    bid_count,
                    end_time,
                    final_price,
                    closed_at,
                    status,
                    location_text,
                    location_text,
                    pickup_address,
                    pickup_address,
                    city,
                    city,
                    state,
                    state,
                    zip_code,
                    zip_code,
                    distance_miles,
                    seller,
                    seller,
                    seller_id,
                    seller_id,
                    agency,
                    agency,
                    auction_name,
                    auction_name,
                    lot_id,
                    lot_id,
                    _json(list(images)) if images is not None else None,
                    image_alt_text,
                    image_alt_text,
                    digest,
                    _json(dict(raw)) if raw is not None else None,
                    legacy_item_id,
                    now,
                    listing_id,
                ),
            )
            is_new = False
        else:
            cursor = self.conn.execute(
                """
                INSERT INTO listings (
                    source_id, source_listing_id, hunt_id, url, title, description, price,
                    currency, original_price, bid_count, end_time, final_price, closed_at,
                    status, location_text, pickup_address, city, state, zip, distance_miles,
                    seller, seller_id, agency, auction_name, lot_id, images, image_alt_text,
                    content_hash, raw, legacy_item_id, first_seen_at, last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?, ?, ?, COALESCE(?, unixepoch()), COALESCE(?, unixepoch()),
                          unixepoch())
                """,
                (
                    source_id,
                    source_listing_id,
                    hunt_id,
                    url,
                    title,
                    description,
                    price,
                    currency,
                    original_price,
                    bid_count,
                    end_time,
                    final_price,
                    closed_at,
                    status,
                    location_text,
                    pickup_address,
                    city,
                    state,
                    zip_code,
                    distance_miles,
                    seller,
                    seller_id,
                    agency,
                    auction_name,
                    lot_id,
                    _json(list(images)) if images is not None else "[]",
                    image_alt_text,
                    digest,
                    _json(dict(raw)) if raw is not None else "{}",
                    legacy_item_id,
                    first_seen_at,
                    now,
                ),
            )
            listing_id = int(cursor.lastrowid or 0)
            is_new = True
        self.conn.commit()
        listing = self.get_listing(listing_id)
        assert listing is not None
        listing["is_new"] = is_new
        return listing

    def get_listing(self, listing_id: int) -> Optional[Dict[str, Any]]:
        """A listing by its id, None when there is none."""
        row = self.conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
        return _row(row)

    def get_listing_by_identity(
        self, source_id: str, source_listing_id: str
    ) -> Optional[Dict[str, Any]]:
        """A listing by its source and native id."""
        row = self.conn.execute(
            "SELECT * FROM listings WHERE source_id = ? AND source_listing_id = ?",
            (source_id, source_listing_id),
        ).fetchone()
        return _row(row)

    def list_listings(
        self,
        *,
        hunt_id: str | None = None,
        source_id: str | None = None,
        status: str | None = None,
        content_hash: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """The listings, newest seen first, filtered."""
        clauses: List[str] = []
        params: List[Any] = []
        if hunt_id is not None:
            clauses.append("hunt_id = ?")
            params.append(hunt_id)
        if source_id is not None:
            clauses.append("source_id = ?")
            params.append(source_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if content_hash is not None:
            clauses.append("content_hash = ?")
            params.append(content_hash)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM listings{where} ORDER BY last_seen_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        return _rows(self.conn.execute(sql, params).fetchall())

    def count_listings(self, *, hunt_id: str | None = None) -> int:
        """How many listings a hunt has."""
        if hunt_id is None:
            row = self.conn.execute("SELECT COUNT(*) FROM listings").fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM listings WHERE hunt_id = ?", (hunt_id,)
            ).fetchone()
        return int(row[0])

    def duplicates_of(self, listing_id: int) -> List[Dict[str, Any]]:
        """The other listings of the same item (the same content hash)."""
        listing = self.get_listing(listing_id)
        if listing is None:
            return []
        rows = self.conn.execute(
            "SELECT * FROM listings WHERE content_hash = ? AND id != ? ORDER BY id",
            (listing["content_hash"], listing_id),
        ).fetchall()
        return _rows(rows)

    def set_local_images(self, listing_id: int, paths: Sequence[str]) -> None:
        """Keep the paths of the listing's local copies of its images."""
        self.conn.execute(
            "UPDATE listings SET local_images = ?, updated_at = unixepoch() WHERE id = ?",
            (_json(list(paths)), listing_id),
        )
        self.conn.commit()

    def set_status(
        self,
        listing_id: int,
        status: str,
        *,
        final_price: float | None = None,
        closed_at: float | None = None,
    ) -> None:
        """Set a listing's status (active / ended / sold / won)."""
        self.conn.execute(
            """
            UPDATE listings SET
                status = ?,
                final_price = COALESCE(?, final_price),
                closed_at = COALESCE(?, closed_at),
                updated_at = unixepoch()
            WHERE id = ?
            """,
            (status, final_price, closed_at, listing_id),
        )
        self.conn.commit()

    # --- verdicts -------------------------------------------------------------------------

    def add_verdict(
        self,
        *,
        listing_id: int,
        hunt_id: str | None,
        verdict: str,
        confidence: float | None = None,
        reasoning: str = "",
        rules_version: int = 0,
        model: str = "",
        evaluator: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        created_at: float | None = None,
    ) -> Dict[str, Any]:
        """Write a verdict about a listing, under a version of the rules.

        A listing has one verdict per version of the rules: a new verdict under the same
        version replaces the older one.
        """
        self.conn.execute(
            """
            INSERT INTO verdicts (listing_id, hunt_id, verdict, confidence, reasoning,
                                  rules_version, model, evaluator, tokens_in, tokens_out,
                                  cost_usd, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, unixepoch()))
            ON CONFLICT (listing_id, rules_version) DO UPDATE SET
                hunt_id = excluded.hunt_id,
                verdict = excluded.verdict,
                confidence = excluded.confidence,
                reasoning = excluded.reasoning,
                model = excluded.model,
                evaluator = excluded.evaluator,
                tokens_in = excluded.tokens_in,
                tokens_out = excluded.tokens_out,
                cost_usd = excluded.cost_usd,
                created_at = excluded.created_at
            """,
            (
                listing_id,
                hunt_id,
                verdict,
                confidence,
                reasoning,
                rules_version,
                model,
                evaluator,
                tokens_in,
                tokens_out,
                cost_usd,
                created_at,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM verdicts WHERE listing_id = ? AND rules_version = ?",
            (listing_id, rules_version),
        ).fetchone()
        result = _row(row)
        assert result is not None
        return result

    def list_verdicts(
        self,
        *,
        hunt_id: str | None = None,
        listing_id: int | None = None,
        verdict: str | None = None,
    ) -> List[Dict[str, Any]]:
        """The verdicts, newest first."""
        clauses: List[str] = []
        params: List[Any] = []
        if hunt_id is not None:
            clauses.append("hunt_id = ?")
            params.append(hunt_id)
        if listing_id is not None:
            clauses.append("listing_id = ?")
            params.append(listing_id)
        if verdict is not None:
            clauses.append("verdict = ?")
            params.append(verdict)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM verdicts{where} ORDER BY created_at DESC, id DESC", params
        ).fetchall()
        return _rows(rows)

    def latest_verdict(self, listing_id: int) -> Optional[Dict[str, Any]]:
        """The newest verdict about a listing, None when there is none."""
        row = self.conn.execute(
            "SELECT * FROM verdicts WHERE listing_id = ? ORDER BY rules_version DESC, "
            "created_at DESC LIMIT 1",
            (listing_id,),
        ).fetchone()
        return _row(row)

    # --- user actions ---------------------------------------------------------------------

    def add_user_action(
        self,
        *,
        hunt_id: str | None,
        action: str,
        listing_id: int | None = None,
        note: str = "",
        processed: bool = False,
        rules_version: int = 0,
        created_at: float | None = None,
    ) -> Dict[str, Any]:
        """Record what the user did with a listing: the refinement service's input."""
        self.conn.execute(
            """
            INSERT INTO user_actions (listing_id, hunt_id, action, note, created_at,
                                      processed, rules_version)
            VALUES (?, ?, ?, ?, COALESCE(?, unixepoch()), ?, ?)
            """,
            (listing_id, hunt_id, action, note, created_at, int(processed), rules_version),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM user_actions WHERE id = last_insert_rowid()"
        ).fetchone()
        result = _row(row)
        assert result is not None
        return result

    def list_user_actions(
        self,
        *,
        hunt_id: str | None = None,
        processed: bool | None = None,
        since: float | None = None,
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        """The user's actions, oldest first (the order the refinement reads them in)."""
        clauses: List[str] = []
        params: List[Any] = []
        if hunt_id is not None:
            clauses.append("hunt_id = ?")
            params.append(hunt_id)
        if processed is not None:
            clauses.append("processed = ?")
            params.append(int(processed))
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM user_actions{where} ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return _rows(self.conn.execute(sql, params).fetchall())

    def mark_actions_processed(self, action_ids: Sequence[int]) -> int:
        """Mark the actions as read by the refinement service."""
        if not action_ids:
            return 0
        placeholders = ",".join("?" * len(action_ids))
        cursor = self.conn.execute(
            f"UPDATE user_actions SET processed = 1 WHERE id IN ({placeholders})",
            list(action_ids),
        )
        self.conn.commit()
        return cursor.rowcount

    # --- watchlist ------------------------------------------------------------------------

    def watch(
        self,
        listing_id: int,
        *,
        hunt_id: str | None = None,
        note: str = "",
        alert_on_price_drop: bool = True,
        alert_on_end: bool = True,
    ) -> Dict[str, Any]:
        """Follow a listing; a listing is followed once."""
        self.conn.execute(
            """
            INSERT INTO watchlist (listing_id, hunt_id, note, added_at, alert_on_price_drop,
                                   alert_on_end)
            VALUES (?, ?, ?, unixepoch(), ?, ?)
            ON CONFLICT (listing_id) DO UPDATE SET
                hunt_id = excluded.hunt_id,
                note = excluded.note,
                alert_on_price_drop = excluded.alert_on_price_drop,
                alert_on_end = excluded.alert_on_end
            """,
            (listing_id, hunt_id, note, int(alert_on_price_drop), int(alert_on_end)),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM watchlist WHERE listing_id = ?", (listing_id,)
        ).fetchone()
        result = _row(row)
        assert result is not None
        return result

    def unwatch(self, listing_id: int) -> bool:
        """Stop following a listing; False when it was not followed."""
        cursor = self.conn.execute("DELETE FROM watchlist WHERE listing_id = ?", (listing_id,))
        self.conn.commit()
        return cursor.rowcount > 0

    def list_watchlist(self, *, hunt_id: str | None = None) -> List[Dict[str, Any]]:
        """The followed listings, newest first."""
        if hunt_id is None:
            rows = self.conn.execute(
                "SELECT * FROM watchlist ORDER BY added_at DESC, id DESC"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM watchlist WHERE hunt_id = ? ORDER BY added_at DESC, id DESC",
                (hunt_id,),
            ).fetchall()
        return _rows(rows)

    # --- the rules ------------------------------------------------------------------------

    def add_rule_version(
        self,
        *,
        hunt_id: str | None,
        content: str,
        change_summary: str = "",
        source: str = "human",
        created_at: float | None = None,
        version: int | None = None,
    ) -> int:
        """Keep a new version of the taste rules; the version it gets."""
        if version is None:
            version = self.current_rule_version() + 1
        self.conn.execute(
            """
            INSERT INTO taste_rule_versions (version, hunt_id, content, change_summary, source,
                                            created_at)
            VALUES (?, ?, ?, ?, ?, COALESCE(?, unixepoch()))
            """,
            (version, hunt_id, content, change_summary, source, created_at),
        )
        self.conn.commit()
        return int(version)

    def get_rule_version(self, version: int) -> Optional[Dict[str, Any]]:
        """A version of the rules by its number."""
        row = self.conn.execute(
            "SELECT * FROM taste_rule_versions WHERE version = ?", (version,)
        ).fetchone()
        return _row(row)

    def current_rule_version(self) -> int:
        """The newest version of the rules, 0 when there is none."""
        row = self.conn.execute("SELECT MAX(version) FROM taste_rule_versions").fetchone()
        return int(row[0] or 0)

    def list_rule_versions(self, *, hunt_id: str | None = None) -> List[Dict[str, Any]]:
        """The versions of the rules, newest first."""
        if hunt_id is None:
            rows = self.conn.execute(
                "SELECT * FROM taste_rule_versions ORDER BY version DESC"
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM taste_rule_versions WHERE hunt_id = ? ORDER BY version DESC",
                (hunt_id,),
            ).fetchall()
        return _rows(rows)

    def add_pending_change(
        self,
        *,
        hunt_id: str | None,
        proposed_yaml: str,
        diff_summary: str = "",
        affected_listings: int = 0,
    ) -> Dict[str, Any]:
        """Record a proposed change of the rules; a human applies it."""
        self.conn.execute(
            """
            INSERT INTO pending_rule_changes (hunt_id, proposed_yaml, diff_summary,
                                              affected_listings, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', unixepoch())
            """,
            (hunt_id, proposed_yaml, diff_summary, affected_listings),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM pending_rule_changes WHERE id = last_insert_rowid()"
        ).fetchone()
        result = _row(row)
        assert result is not None
        return result

    def list_pending_changes(
        self, *, hunt_id: str | None = None, status: str | None = None
    ) -> List[Dict[str, Any]]:
        """The proposed changes of the rules, newest first."""
        clauses: List[str] = []
        params: List[Any] = []
        if hunt_id is not None:
            clauses.append("hunt_id = ?")
            params.append(hunt_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM pending_rule_changes{where} ORDER BY created_at DESC, id DESC",
            params,
        ).fetchall()
        return _rows(rows)

    def apply_pending_change(self, change_id: int) -> bool:
        """Mark a proposed change as applied; False when it is not pending."""
        cursor = self.conn.execute(
            "UPDATE pending_rule_changes SET status = 'applied', applied_at = unixepoch() "
            "WHERE id = ? AND status = 'pending'",
            (change_id,),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def discard_pending_change(self, change_id: int) -> bool:
        """Mark a proposed change as discarded; False when it is not pending."""
        cursor = self.conn.execute(
            "UPDATE pending_rule_changes SET status = 'discarded' WHERE id = ? AND "
            "status = 'pending'",
            (change_id,),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    # --- the health of the sources --------------------------------------------------------

    def set_source_health(
        self,
        source_id: str,
        *,
        state: str,
        message: str = "",
        session_valid: bool | None = None,
        error: bool = False,
        now: float | None = None,
    ) -> Dict[str, Any]:
        """Set the state of a source: one row per source, updated.

        A failure counts up; a success resets the count and remembers when the source last
        worked.
        """
        stamp = now if now is not None else None
        row = self.conn.execute(
            "SELECT consecutive_failures FROM source_health WHERE source_id = ?", (source_id,)
        ).fetchone()
        failures = int(row["consecutive_failures"]) if row is not None else 0
        failures = failures + 1 if error else 0
        # a success remembers when the source last worked; a failure does not
        success_at = None if error else stamp
        self.conn.execute(
            """
            INSERT INTO source_health (source_id, state, session_valid, message,
                                       consecutive_failures, last_success_at, last_attempt_at,
                                       updated_at)
            VALUES (?, ?, ?, ?, ?, COALESCE(?, unixepoch()), COALESCE(?, unixepoch()),
                    COALESCE(?, unixepoch()))
            ON CONFLICT (source_id) DO UPDATE SET
                state = excluded.state,
                session_valid = excluded.session_valid,
                message = excluded.message,
                consecutive_failures = excluded.consecutive_failures,
                last_success_at = COALESCE(excluded.last_success_at, source_health.last_success_at),
                last_attempt_at = excluded.last_attempt_at,
                updated_at = excluded.updated_at
            """,
            (
                source_id,
                state,
                None if session_valid is None else int(session_valid),
                message,
                failures,
                success_at,
                stamp,
                stamp,
            ),
        )
        self.conn.commit()
        health = self.get_source_health(source_id)
        assert health is not None
        return health

    def get_source_health(self, source_id: str) -> Optional[Dict[str, Any]]:
        """The state of a source, None when it has never run."""
        row = self.conn.execute(
            "SELECT * FROM source_health WHERE source_id = ?", (source_id,)
        ).fetchone()
        return _row(row)

    def list_source_health(self) -> List[Dict[str, Any]]:
        """The state of every source, by id."""
        rows = self.conn.execute("SELECT * FROM source_health ORDER BY source_id").fetchall()
        return _rows(rows)

    # --- the runs -------------------------------------------------------------------------

    def start_run(
        self,
        *,
        source_id: str,
        hunt_id: str | None = None,
        search_id: str = "",
        run_token: str = "",
        started_at: float | None = None,
    ) -> Dict[str, Any]:
        """Record the start of a run of one source."""
        self.conn.execute(
            """
            INSERT INTO runs (hunt_id, source_id, search_id, run_token, started_at, status)
            VALUES (?, ?, ?, ?, COALESCE(?, unixepoch()), 'running')
            """,
            (hunt_id, source_id, search_id, run_token, started_at),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM runs WHERE id = last_insert_rowid()").fetchone()
        result = _row(row)
        assert result is not None
        return result

    def finish_run(
        self,
        run_id: int,
        *,
        status: str = "ok",
        listings_seen: int = 0,
        listings_new: int = 0,
        listings_filtered: int = 0,
        ai_calls: int = 0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        error_kind: str = "",
        error_detail: str = "",
        finished_at: float | None = None,
    ) -> Optional[Dict[str, Any]]:
        """Record the end of a run, with what it found and what it cost."""
        self.conn.execute(
            """
            UPDATE runs SET
                finished_at = COALESCE(?, unixepoch()),
                status = ?,
                listings_seen = ?,
                listings_new = ?,
                listings_filtered = ?,
                ai_calls = ?,
                tokens_in = ?,
                tokens_out = ?,
                cost_usd = ?,
                error_kind = ?,
                error_detail = ?
            WHERE id = ?
            """,
            (
                finished_at,
                status,
                listings_seen,
                listings_new,
                listings_filtered,
                ai_calls,
                tokens_in,
                tokens_out,
                cost_usd,
                error_kind,
                error_detail,
                run_id,
            ),
        )
        self.conn.commit()
        return self.get_run(run_id)

    def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        """A run by its id."""
        row = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _row(row)

    def list_runs(
        self,
        *,
        hunt_id: str | None = None,
        source_id: str | None = None,
        status: str | None = None,
        since: float | None = None,
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        """The runs, newest first."""
        clauses: List[str] = []
        params: List[Any] = []
        if hunt_id is not None:
            clauses.append("hunt_id = ?")
            params.append(hunt_id)
        if source_id is not None:
            clauses.append("source_id = ?")
            params.append(source_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if since is not None:
            clauses.append("started_at >= ?")
            params.append(since)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM runs{where} ORDER BY started_at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return _rows(self.conn.execute(sql, params).fetchall())

    # --- the retention --------------------------------------------------------------------

    def apply_retention(
        self, *, now: float | None = None, listing_days: int = LISTING_RETENTION_DAYS
    ) -> Dict[str, int]:
        """Remove what is too old; what is never removed stays.

        The listings and their verdicts go after ``listing_days`` days (90); the evaluations
        after 30. The user's actions and the versions of the rules are **never** removed: a
        correction about taste outlives the listing it was about.
        """
        import time

        moment = time.time() if now is None else now
        cutoff = moment - listing_days * 24 * 3600
        removed: Dict[str, int] = {"listings": 0, "verdicts": 0, "watchlist": 0}
        # the verdicts and the watchlist go with their listing (the foreign keys do it, but
        # the counts are what the caller logs)
        before = self.conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
        cursor = self.conn.execute("DELETE FROM listings WHERE last_seen_at < ?", (cutoff,))
        removed["listings"] = cursor.rowcount
        after = self.conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
        removed["verdicts"] = int(before) - int(after)
        self.conn.commit()
        return removed


# the function the repository uses, under the name of the parameter that may shadow it
content_hash_fn = content_hash
