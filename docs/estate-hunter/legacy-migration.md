# The legacy database migration: a read path, and what it does not do

This note describes how the legacy estate-hunter database becomes the v2 product tables.
It is the design of the importer in `aimm_core.estate_hunter.importer`, and the plan it
follows is section 3 of the cutover note (`estate-hunter-v2-backend-replacement-and-cutover.md`).

**Nothing here touches the real database.** The importer opens the legacy file read-only,
and the tests build a synthetic legacy database from the legacy schema. The production file
is only ever opened by the operator, on a copy of it.

## The legacy database

| | |
|---|---|
| Where | `/opt/docker/data/estate-hunter/items.db` on bigballs |
| What | one SQLite file, the legacy app's own schema (versions 1 to 4) |
| When | last written 2026-08-27, dormant: no container runs the legacy app |
| Tables | `items`, `monitored_items`, `user_actions`, `taste_rules_versions`, `scrape_log`, `pending_rule_changes`, `schema_migrations` |

The legacy app keeps its listings in `items` (one unified table since version 2), the user's
corrections in `user_actions`, the versions of the taste rules in `taste_rules_versions`, and
what it did in `scrape_log`.

## The rules of the import

The three things that cannot be re-derived are the **user actions**, the **versions of the
taste rules** and the **live `taste_rules.yaml`**. The import copies them as they are. The
**listings** can be re-scraped, but they are imported too, so that the history and the
prices the user already saw are there.

| Legacy | v2 | Rule |
|---|---|---|
| `items.id` | `listings.legacy_item_id` | the v2 id is a new key; the legacy one is kept for traceability |
| `items.source` | `listings.source_id` | lower-cased onto the source vocabulary |
| `items.source_id` | `listings.source_listing_id` | `"<source>:<native-id>"`. When the native id is empty, the identity is `"legacy:<id>"` and the row is **flagged degraded** - the identity is never faked |
| `items.item_url` | `listings.url` | the query string is stripped, so the URL a bookmark holds still resolves |
| `items.item_url` | `listings.raw.legacy_url` | the URL as it was, for the redirect shim |
| `items.title`, `description`, `image_alt_text` | the same | copied |
| `items.auction_name`, `location_city/state/zip`, `distance_miles`, `auction_end_date` | `auction_name`, `city`, `state`, `zip`, `distance_miles`, `end_time` | the legacy timestamps are ISO-8601 strings; they become epoch seconds |
| `items.image_urls`, `local_image_paths` | `listings.images`, `local_images` | JSON in, JSON out |
| `items.item_status` | `listings.status` | `active` and `ended` are the same words |
| `items.content_hash` | `listings.content_hash` | kept; recomputed when the legacy row has none |
| `items.ai_verdict`, `ai_confidence`, `ai_reasoning`, `verdict_at`, `verdict_source` | `verdicts` | **a row of its own.** A `PENDING` verdict becomes **no row**: it says nothing |
| | `verdicts.rules_version` | the version of the rules that was in force when the verdict was made, resolved by time |
| | `verdicts.evaluator` | `ai` becomes `batched` (the legacy really did batch ten), `human` stays `human` |
| `user_actions` | `user_actions` | copied **row for row**, `processed` intact. An action whose item no longer resolves is imported with no listing and a note that says `orphan:` - **it is kept**, because a correction about taste outlives the listing it was about |
| `taste_rules_versions` | `taste_rule_versions` | the content is copied. The version was a **string**; the v2 one is a **number**. A version that is not a number is given the next number, and the original string is kept in the summary |
| `pending_rule_changes` | `pending_rule_changes` | one to one. `affected_items_count` becomes `affected_listings` |
| `monitored_items` | `watchlist` | `flagged_at` becomes `added_at` |
| `monitored_items.final_price` | `listings.final_price` | the price a watched auction ended at belongs to the listing |
| `scrape_log` | `runs` | the status is `legacy`; `items_found` becomes `listings_seen` |
| `items.id` | `legacy_id_map` | the map from a legacy id to the listing it became, so a bookmark to `/item/<id>` still resolves |

## What the importer refuses to do

* **It does not write to the source.** The legacy file is opened `mode=ro`: no WAL write, no
  `-shm` file on it. The import is a one-way street.
* **It does not guess the schema.** A legacy database that is at a version the importer does
  not know is refused, and so is one that was never migrated: the operator runs the legacy app
  once so that it migrates, and comes back.
* **It does not invent an identity.** A legacy row whose native id is empty gets a degraded
  identity and is listed in the report, rather than a made-up native id that would collide
  later.
* **It does not drop a correction.** An orphan action is kept.

## What is NOT here

* **The script.** The cutover plan puts the migration script (`scripts/migrate_legacy_db.py`)
  and the discovery script in the **`faultoverload/estate-hunter`** repository, because they
  are one-off operator tools and never part of the deploy path. This note is the design; the
  script is another card's work.
* **The seeds.** The hunts, the sources and the searches are **seeded**, not migrated: the
  `sources` rows come from the source vocabulary, all disabled by default, and the `searches`
  from the deployed `config.yaml` on bigballs (not from the clone).
* **The assertions.** The rehearsal assertions of section 3.7 (ten checks, run against a copy)
  belong to the script, not to the importer.

## What the operator does, in order

1. **Inspect the production file, read-only.** The discovery script reports the schema
   version, the tables, the row counts, the per-source breakdown and the PRAGMAs. Nothing is
   written.
2. **Take a backup** of the source with `sqlite3 ... ".backup"` - an online backup, so the
   WAL is in it - and note the path. The backup is taken **before** any write.
3. **Rehearse against a copy.** The migration runs against a copy of the source and a local
   target; the assertions run against the copy; the restore from the backup is proved. Only
   then does the production path run.
4. **Run it for real**, against the v2 store, with the backup already taken.
5. **Check the counts.** The report says how many rows each table got, and the assertions
   compare them with the legacy counts.

## The counts that must match

| Check | Must be |
|---|---|
| `listings` | the number of legacy `items` (minus the rows rejected by the `(source_id, url)` unique constraint - the report lists every rejected row and its reason) |
| `verdicts` | the number of legacy `items` whose `ai_verdict` is not `PENDING` |
| `user_actions` | the number of legacy `user_actions`, **exactly** |
| `watchlist` | the number of legacy `monitored_items` |
| `taste_rule_versions` | the number of legacy `taste_rules_versions`, every version string either reproduced as a number or listed as remapped |
| `pending_rule_changes` | the number of legacy `pending_rule_changes` |
| `legacy_id_map` | one row per imported listing |
| `PRAGMA foreign_key_check` | no rows |
| `PRAGMA integrity_check` | `ok` |
