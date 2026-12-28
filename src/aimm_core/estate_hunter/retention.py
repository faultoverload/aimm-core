"""The retention of the product tables: what is too old goes, and what is not, stays.

AIMM's ``clean`` stage removes the entries its own store no longer needs. The product
tables need the same treatment, with the rules the plan settled:

* the **listings** and their **verdicts** go after 90 days;
* the **evaluations** go after 30 days (that is AIMM's own history, not ours);
* the **user actions** and the **versions of the taste rules** are **never** removed: a
  correction about taste outlives the listing it was about, and the rules a proposal was
  built against must stay readable.

The hook runs from the ``clean`` stage, on the same SQLite file the engine writes, so the
removal happens in the engine's own writer and no second writer touches the file.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Dict, Optional

__all__ = [
    "EVALUATION_RETENTION_DAYS",
    "LISTING_RETENTION_DAYS",
    "RETENTION_DAYS",
    "clean_product_tables",
    "clean_store",
    "product_store_path",
]

logger = logging.getLogger(__name__)

# the days a listing and its verdicts are kept (the plan: 90)
LISTING_RETENTION_DAYS = 90
# the days an evaluation is kept (AIMM's own history: 30)
EVALUATION_RETENTION_DAYS = 30

# the retention of every table the hook touches, by name
RETENTION_DAYS: Dict[str, int] = {
    "listings": LISTING_RETENTION_DAYS,
    "verdicts": LISTING_RETENTION_DAYS,
}


def product_store_path(store: Any) -> Optional[str]:
    """The path of the SQLite file a store writes, None when it is not one.

    Only the SQLite store has a file the product tables can live in: another store keeps
    its data elsewhere, and the product tables are not there.
    """
    path = getattr(store, "path", None)
    if not isinstance(path, str) or not path or path == ":memory:":
        return None
    return path


def clean_product_tables(
    conn: sqlite3.Connection,
    *,
    now: Optional[float] = None,
    listing_days: int = LISTING_RETENTION_DAYS,
    evaluation_days: int = EVALUATION_RETENTION_DAYS,
) -> Dict[str, int]:
    """Remove what is too old from the product tables; what was removed, by table.

    The listings and their verdicts go after ``listing_days`` days. The evaluations go
    after ``evaluation_days`` days. The user actions and the versions of the taste rules
    are never touched.
    """
    import time

    moment = time.time() if now is None else now
    removed: Dict[str, int] = {}

    listing_cutoff = moment - listing_days * 24 * 3600
    # the verdicts and the watchlist go with their listing: the foreign keys do it, but
    # the counts are what the caller logs
    before = conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
    cursor = conn.execute("DELETE FROM listings WHERE last_seen_at < ?", (listing_cutoff,))
    removed["listings"] = cursor.rowcount
    after = conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
    removed["verdicts"] = int(before) - int(after)

    # the evaluations are AIMM's own table: the same 30 days it keeps them itself. The
    # column is the one the store's own ``evaluation_delete`` uses.
    evaluation_cutoff = moment - evaluation_days * 24 * 3600
    try:
        cursor = conn.execute("DELETE FROM evaluations WHERE time < ?", (evaluation_cutoff,))
        removed["evaluations"] = cursor.rowcount
    except sqlite3.Error as error:
        # the table may be named differently, or not be there at all: the retention of
        # the product tables must not fail because of it
        logger.info("The evaluations were not cleaned: %s", error)
        removed["evaluations"] = 0

    conn.commit()
    return removed


def clean_store(store: Any, now: Optional[float] = None) -> int:
    """Clean the product tables of a store; how many rows were removed.

    This is what the ``clean`` stage calls. A store whose product tables are not there
    (a store that keeps its data elsewhere, or a database without the schema yet) is
    left alone: the cleaning of the product tables must never fail the engine's own
    cleaning.
    """
    connection = getattr(store, "product_connection", None)
    if connection is None:
        return 0
    try:
        conn = connection()
    except Exception:  # a store that has no database connection
        return 0
    if conn is None:
        return 0
    try:
        removed = clean_product_tables(conn, now=now)
    except sqlite3.Error as error:
        logger.info("The product tables were not cleaned: %s", error)
        return 0
    return sum(removed.values())
