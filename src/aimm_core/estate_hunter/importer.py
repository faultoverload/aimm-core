"""The importer: the legacy database becomes the product tables.

The legacy estate-hunter app kept its listings in one SQLite file (``items.db``) with a
schema of its own. The v2 engine keeps them in the product tables. This importer reads the
legacy file and writes the product tables.

**The legacy file is only ever read.** The importer opens it read-only, so it cannot write
to it, and it never deletes anything from it.

The rules of the import are the ones the cutover plan settled:

* the **listings** keep the legacy id in ``legacy_item_id``, and every legacy id is
  written to ``legacy_id_map``, so a bookmark still resolves;
* the **verdicts** become rows of their own, and a ``PENDING`` verdict becomes no row at
  all;
* the **user actions** are copied row for row, orphans included: a correction about taste
  outlives the listing it was about;
* the **versions of the rules** keep their content, and their version is turned into a
  number;
* the **scrape log** becomes the runs, marked as legacy.

The tests build a legacy database from the legacy schema, so nothing here touches the real
one.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from .repository import Repository, content_hash

__all__ = [
    "DEFAULT_HUNT_ID",
    "LEGACY_SCHEMA_VERSION",
    "ImportReport",
    "LegacyImportError",
    "LegacyImporter",
    "legacy_source_listing_id",
    "open_legacy_readonly",
    "parse_legacy_time",
]

logger = logging.getLogger(__name__)

# the schema version of the legacy database the importer understands
LEGACY_SCHEMA_VERSION = 4

# the hunt the imported listings belong to
DEFAULT_HUNT_ID = "estate-sale"

# the legacy actions, and the product action each of them becomes
VERDICT_ACTIONS = {
    "reclassify": "reclassify",
    "monitor": "watch",
    "unmonitor": "unwatch",
}


class LegacyImportError(RuntimeError):
    """The legacy database cannot be imported."""


@dataclass
class ImportReport:
    """What the import wrote, and what it could not."""

    listings: int = 0
    verdicts: int = 0
    user_actions: int = 0
    rule_versions: int = 0
    pending_changes: int = 0
    watchlist: int = 0
    runs: int = 0
    id_map: int = 0
    degraded: List[int] = field(default_factory=list)
    orphans: List[int] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        """The report as a plain dictionary, for the JSON report of the script."""
        return {
            "listings": self.listings,
            "verdicts": self.verdicts,
            "user_actions": self.user_actions,
            "rule_versions": self.rule_versions,
            "pending_changes": self.pending_changes,
            "watchlist": self.watchlist,
            "runs": self.runs,
            "id_map": self.id_map,
            "degraded": self.degraded,
            "orphans": self.orphans,
            "warnings": self.warnings,
        }


def open_legacy_readonly(path: Any) -> sqlite3.Connection:
    """The legacy database, opened read-only.

    Read-only means no WAL write and no ``-shm`` file on the source: the file is not
    ours, and it is not to be touched.
    """
    uri = f"file:{path}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def parse_legacy_time(value: Any) -> Optional[float]:
    """A legacy timestamp as epoch seconds.

    The legacy app wrote ISO-8601 strings; the product tables keep epoch seconds. A value
    that is already a number is taken as it is.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        logger.info("The legacy timestamp %r cannot be read; it is left out", value)
        return None


def legacy_source_listing_id(source: str, source_id: str, legacy_id: int) -> Tuple[str, bool]:
    """The stable identity of a legacy listing, and whether it had to be degraded.

    The identity is ``"<source>:<native-id>"``. A legacy row whose native id is empty or
    unstable gets ``"legacy:<id>"`` instead, and is flagged: the rule that the identity is
    stable is never broken by inventing a native id that does not exist.
    """
    source_name = (source or "").strip().lower()
    native = (source_id or "").strip()
    if source_name and native:
        return f"{source_name}:{native}", False
    return f"legacy:{legacy_id}", True


class LegacyImporter:
    """Reads a legacy database and writes the product tables.

    The importer is a one-off tool: it is run against a **copy** of the legacy database,
    never against the production file, and the target it writes is a database of its own.
    """

    def __init__(
        self,
        repository: Repository,
        *,
        hunt_id: str = DEFAULT_HUNT_ID,
        source_map: Optional[Dict[str, str]] = None,
    ) -> None:
        self.repository = repository
        self.hunt_id = hunt_id
        # the legacy source names onto the new vocabulary, when they differ
        self.source_map = source_map or {}

    # --- the whole import --------------------------------------------------------------------

    def run(self, source: sqlite3.Connection) -> ImportReport:
        """Import everything the legacy database holds."""
        report = ImportReport()
        self._check_version(source)

        versions = self._import_rule_versions(source, report)
        self._import_items(source, report)
        self._import_verdicts(source, versions, report)
        self._import_user_actions(source, report)
        self._import_watchlist(source, report)
        self._import_pending_changes(source, report)
        self._import_runs(source, report)
        self.repository.conn.commit()
        return report

    # --- the guards ---------------------------------------------------------------------------

    def _check_version(self, source: sqlite3.Connection) -> None:
        """The legacy schema must be one the importer knows."""
        try:
            row = source.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        except sqlite3.Error as error:
            raise LegacyImportError(
                f"the legacy database has no schema_migrations table ({error})"
            ) from error
        version = int(row[0] or 0)
        if version < LEGACY_SCHEMA_VERSION:
            raise LegacyImportError(
                f"the legacy database is at schema version {version}; "
                f"{LEGACY_SCHEMA_VERSION} is needed. Run the legacy app once so it migrates."
            )
        if version > LEGACY_SCHEMA_VERSION:
            raise LegacyImportError(
                f"the legacy database is at schema version {version}; this importer knows "
                f"{LEGACY_SCHEMA_VERSION}. Refusing to guess."
            )

    # --- the items ----------------------------------------------------------------------------

    def _import_items(self, source: sqlite3.Connection, report: ImportReport) -> None:
        """The legacy items become listings."""
        rows = source.execute("SELECT * FROM items ORDER BY id").fetchall()
        for row in rows:
            legacy_id = int(row["id"])
            source_id = self._source_of(row["source"])
            identity, degraded = legacy_source_listing_id(
                row["source"], row["source_id"], legacy_id
            )
            if degraded:
                report.degraded.append(legacy_id)

            url = _strip_query(row["item_url"] or "")
            images = _json_list(row["image_urls"])
            local_images = _json_list(row["local_image_paths"])
            raw: Dict[str, Any] = {"legacy_url": row["item_url"] or ""}
            if row["results_url"]:
                raw["results_url"] = row["results_url"]

            listing = self.repository.upsert_listing(
                source_id=source_id,
                source_listing_id=identity,
                hunt_id=self.hunt_id,
                url=url,
                title=row["title"] or "",
                description=row["description"] or "",
                price=row["price"],
                currency=None,
                end_time=parse_legacy_time(row["auction_end_date"]),
                status=row["item_status"] or "active",
                city=row["location_city"] or "",
                state=row["location_state"] or "",
                zip_code=row["location_zip"] or "",
                distance_miles=row["distance_miles"],
                auction_name=row["auction_name"] or "",
                images=images,
                image_alt_text=row["image_alt_text"] or "",
                content_hash=row["content_hash"]
                or content_hash(row["title"] or "", row["description"] or ""),
                raw=raw,
                legacy_item_id=legacy_id,
                first_seen_at=parse_legacy_time(row["collected_at"]),
                last_seen_at=parse_legacy_time(row["collected_at"]),
            )
            if local_images:
                self.repository.set_local_images(int(listing["id"]), local_images)
            report.listings += 1
            self._write_id_map(legacy_id, int(listing["id"]), row["item_url"] or "")
            report.id_map += 1

    def _write_id_map(self, legacy_id: int, listing_id: int, legacy_url: str) -> None:
        """The map from a legacy id to the listing it became."""
        self.repository.conn.execute(
            "INSERT OR REPLACE INTO legacy_id_map (legacy_item_id, listing_id, legacy_url, "
            "imported_at) VALUES (?, ?, ?, unixepoch())",
            (legacy_id, listing_id, legacy_url),
        )

    def _source_of(self, source: Any) -> str:
        """The source name in the new vocabulary."""
        name = (source or "").strip().lower()
        return self.source_map.get(name, name)

    # --- the verdicts -------------------------------------------------------------------------

    def _import_rule_versions(
        self, source: sqlite3.Connection, report: ImportReport
    ) -> List[Tuple[float, int]]:
        """The legacy rule versions become versions of the rules.

        The legacy version was a string; the product table keeps a number. A version that
        is not a number is given the next number, and the original is kept in the summary.
        The result is the list of ``(created_at, version)`` the verdicts are resolved
        against.
        """
        versions: List[Tuple[float, int]] = []
        rows = source.execute(
            "SELECT * FROM taste_rules_versions ORDER BY CAST(version AS INTEGER), id"
        ).fetchall()
        for row in rows:
            original = str(row["version"])
            summary = row["change_summary"] or ""
            try:
                number = int(original)
            except ValueError:
                number = self.repository.current_rule_version() + 1
                summary = f"legacy version {original} (text). {summary}".strip()
            else:
                # a number that is already taken is given the next free one
                if number <= self.repository.current_rule_version():
                    number = self.repository.current_rule_version() + 1
            self.repository.add_rule_version(
                hunt_id=self.hunt_id,
                content=row["content"] or "",
                change_summary=summary,
                source="human",
                created_at=parse_legacy_time(row["created_at"]),
                version=number,
            )
            report.rule_versions += 1
            versions.append((parse_legacy_time(row["created_at"]) or 0.0, number))
        versions.sort()
        return versions

    def _import_verdicts(
        self,
        source: sqlite3.Connection,
        rule_versions: List[Tuple[float, int]],
        report: ImportReport,
    ) -> None:
        """The legacy verdicts become rows of their own.

        A ``PENDING`` verdict becomes no row: it says nothing. The rules version of a
        verdict is the one that was in force when it was made.
        """
        rows = source.execute("SELECT * FROM items ORDER BY id").fetchall()
        for row in rows:
            verdict = (row["ai_verdict"] or "").strip().upper()
            if not verdict or verdict == "PENDING":
                continue
            listing_id = self._listing_of(int(row["id"]))
            if listing_id is None:
                continue
            verdict_at = parse_legacy_time(row["verdict_at"]) or parse_legacy_time(
                row["collected_at"]
            )
            evaluator = (row["verdict_source"] or "ai").strip().lower()
            self.repository.add_verdict(
                listing_id=listing_id,
                hunt_id=self.hunt_id,
                verdict=verdict,
                confidence=row["ai_confidence"],
                reasoning=row["ai_reasoning"] or "",
                rules_version=self._rules_version_at(rule_versions, verdict_at),
                evaluator="batched" if evaluator == "ai" else evaluator,
                created_at=verdict_at,
            )
            report.verdicts += 1

    def _rules_version_at(self, versions: List[Tuple[float, int]], moment: Optional[float]) -> int:
        """The version of the rules that was in force at that moment."""
        if moment is None:
            return 0
        found = 0
        for created_at, version in versions:
            if created_at <= moment:
                found = version
            else:
                break
        return found

    def _listing_of(self, legacy_id: int) -> Optional[int]:
        """The listing a legacy item became."""
        row = self.repository.conn.execute(
            "SELECT listing_id FROM legacy_id_map WHERE legacy_item_id = ?", (legacy_id,)
        ).fetchone()
        return int(row[0]) if row else None

    # --- the user's actions -------------------------------------------------------------------

    def _import_user_actions(self, source: sqlite3.Connection, report: ImportReport) -> None:
        """The legacy user actions are copied row for row.

        An action whose item no longer resolves is imported with no listing, and a note
        that says so: it is kept, because a correction about taste outlives the listing it
        was about.
        """
        rows = source.execute("SELECT * FROM user_actions ORDER BY id").fetchall()
        for row in rows:
            listing_id = self._listing_of(int(row["item_id"]))
            action = VERDICT_ACTIONS.get((row["action_type"] or "").strip().lower(), "ignore")
            note = ""
            if listing_id is None:
                note = f"orphan: the legacy item {row['item_id']} is not there"
                report.orphans.append(int(row["id"]))
            self.repository.add_user_action(
                hunt_id=self.hunt_id,
                action=action,
                listing_id=listing_id,
                note=note,
                processed=bool(row["processed"]),
                created_at=parse_legacy_time(row["created_at"]),
            )
            report.user_actions += 1

    # --- the watchlist -------------------------------------------------------------------------

    def _import_watchlist(self, source: sqlite3.Connection, report: ImportReport) -> None:
        """The legacy monitored items become the watchlist."""
        rows = source.execute("SELECT * FROM monitored_items ORDER BY item_id").fetchall()
        for row in rows:
            listing_id = self._listing_of(int(row["item_id"]))
            if listing_id is None:
                continue
            self.repository.watch(listing_id, hunt_id=self.hunt_id)
            report.watchlist += 1
            # the final price of a watched auction belongs to the listing
            if row["final_price"] is not None:
                self.repository.conn.execute(
                    "UPDATE listings SET final_price = ? WHERE id = ?",
                    (row["final_price"], listing_id),
                )

    # --- the pending changes -------------------------------------------------------------------

    def _import_pending_changes(self, source: sqlite3.Connection, report: ImportReport) -> None:
        """The legacy pending rule changes are copied as they are."""
        rows = source.execute("SELECT * FROM pending_rule_changes ORDER BY id").fetchall()
        for row in rows:
            self.repository.conn.execute(
                "INSERT INTO pending_rule_changes (hunt_id, proposed_yaml, diff_summary, "
                "affected_listings, status, created_at, applied_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    self.hunt_id,
                    row["proposed_yaml"] or "",
                    row["diff_summary"] or "",
                    int(row["affected_items_count"] or 0),
                    row["status"] or "pending",
                    parse_legacy_time(row["created_at"]) or 0.0,
                    parse_legacy_time(row["applied_at"]),
                ),
            )
            report.pending_changes += 1

    # --- the runs -------------------------------------------------------------------------------

    def _import_runs(self, source: sqlite3.Connection, report: ImportReport) -> None:
        """The legacy scrape log becomes the runs."""
        rows = source.execute("SELECT * FROM scrape_log ORDER BY id").fetchall()
        for row in rows:
            self.repository.conn.execute(
                "INSERT INTO runs (hunt_id, source_id, started_at, finished_at, status, "
                "listings_seen, listings_new, error_kind, error_detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.hunt_id,
                    self._source_of(row["source"]),
                    parse_legacy_time(row["started_at"]) or 0.0,
                    parse_legacy_time(row["completed_at"]),
                    "legacy",
                    int(row["items_found"] or 0),
                    int(row["items_new"] or 0),
                    "legacy",
                    (row["errors"] or "")[:2048],
                ),
            )
            report.runs += 1


# --- the small helpers ------------------------------------------------------------------------


def _strip_query(url: str) -> str:
    """A URL without its query string: the identity of a listing."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _json_list(value: Any) -> List[str]:
    """A legacy JSON column as a list of strings."""
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str)]
