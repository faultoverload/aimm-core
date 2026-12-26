-- The estate-hunter product schema, version 1.
--
-- These tables live in the same SQLite file as aimm's own tables (cache, evaluations, queue,
-- schedule, state), written by the engine and read through the API. The engine is the only
-- writer; the viewer reads read-only.
--
-- Conventions (A1 section 4.1):
--   * every id is INTEGER PRIMARY KEY AUTOINCREMENT, unless the column says otherwise
--   * every *_at column is epoch seconds (REAL)
--   * a TEXT column holding JSON is noted
--   * money columns are REAL (major units) with a separate currency TEXT
--
-- The migrations module (aimm_core.estate_hunter.migrations) applies this file; the file and
-- the migrations must stay in step (tests/test_migrations.py checks it).

-- The hunts: one AIMM tenant each, with the item searched for.
CREATE TABLE IF NOT EXISTS hunts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    -- the AIMM tenant and the [item.*] name this hunt runs; empty until it is bound
    tenant TEXT NOT NULL DEFAULT '',
    item TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    max_price REAL,
    max_distance_miles REAL,
    home_zip TEXT DEFAULT '',
    price_currency TEXT NOT NULL DEFAULT 'USD',
    threshold TEXT NOT NULL DEFAULT 'INTEREST',
    created_at REAL NOT NULL DEFAULT (unixepoch()),
    updated_at REAL NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_hunts_tenant ON hunts (tenant);

-- The listings: what the collectors found. One row per (source, native id).
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    -- "<source>:<native-id>" (A1 rule 1); stable across re-lists and price changes
    source_listing_id TEXT NOT NULL,
    hunt_id TEXT REFERENCES hunts (id),
    url TEXT NOT NULL,
    title TEXT DEFAULT '',
    description TEXT DEFAULT '',
    price REAL,
    currency TEXT,
    original_price REAL,
    bid_count INTEGER,
    end_time REAL,
    final_price REAL,
    closed_at REAL,
    status TEXT NOT NULL DEFAULT 'active',  -- active / ended / sold / won
    location_text TEXT DEFAULT '',
    pickup_address TEXT DEFAULT '',
    city TEXT DEFAULT '',
    state TEXT DEFAULT '',
    zip TEXT DEFAULT '',
    distance_miles REAL,
    seller TEXT DEFAULT '',
    seller_id TEXT DEFAULT '',
    agency TEXT DEFAULT '',
    auction_name TEXT DEFAULT '',
    lot_id TEXT DEFAULT '',
    images TEXT DEFAULT '[]',  -- JSON: the remote image URLs
    local_images TEXT DEFAULT '[]',  -- JSON: the paths of the local copies
    image_alt_text TEXT DEFAULT '',
    content_hash TEXT NOT NULL,
    raw TEXT DEFAULT '{}',  -- JSON: the source payload
    -- the legacy items.id, when the listing came from the legacy database
    legacy_item_id INTEGER,
    first_seen_at REAL NOT NULL DEFAULT (unixepoch()),
    last_seen_at REAL NOT NULL DEFAULT (unixepoch()),
    updated_at REAL NOT NULL DEFAULT (unixepoch()),
    UNIQUE (source_id, source_listing_id),
    UNIQUE (source_id, url)
);
CREATE INDEX IF NOT EXISTS idx_listings_content_hash ON listings (content_hash);
CREATE INDEX IF NOT EXISTS idx_listings_hunt ON listings (hunt_id);
CREATE INDEX IF NOT EXISTS idx_listings_status ON listings (status);
CREATE INDEX IF NOT EXISTS idx_listings_end_time ON listings (end_time);
CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings (last_seen_at);

-- The verdicts: what the AI (or a human) decided about a listing, under a version of the rules.
CREATE TABLE IF NOT EXISTS verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL REFERENCES listings (id) ON DELETE CASCADE,
    hunt_id TEXT REFERENCES hunts (id),
    verdict TEXT NOT NULL,  -- INTEREST / MAYBE / SKIP
    confidence REAL,
    reasoning TEXT DEFAULT '',
    rules_version INTEGER NOT NULL DEFAULT 0,
    model TEXT DEFAULT '',
    evaluator TEXT DEFAULT '',  -- batched / per_listing / human
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT (unixepoch()),
    UNIQUE (listing_id, rules_version)
);
CREATE INDEX IF NOT EXISTS idx_verdicts_hunt ON verdicts (hunt_id);
CREATE INDEX IF NOT EXISTS idx_verdicts_verdict ON verdicts (verdict);

-- The user's corrections: the input of the refinement service. Never deleted.
CREATE TABLE IF NOT EXISTS user_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER REFERENCES listings (id) ON DELETE SET NULL,
    hunt_id TEXT REFERENCES hunts (id),
    action TEXT NOT NULL,  -- interest / maybe / skip / watch / unwatch / buy / ignore
    note TEXT DEFAULT '',
    created_at REAL NOT NULL DEFAULT (unixepoch()),
    processed INTEGER NOT NULL DEFAULT 0,
    rules_version INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_user_actions_hunt ON user_actions (hunt_id);
CREATE INDEX IF NOT EXISTS idx_user_actions_processed ON user_actions (processed);

-- The versions of the taste rules. Never deleted: a proposal is built against one.
CREATE TABLE IF NOT EXISTS taste_rule_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version INTEGER NOT NULL UNIQUE,
    hunt_id TEXT REFERENCES hunts (id),
    content TEXT NOT NULL,  -- the YAML
    change_summary TEXT DEFAULT '',
    source TEXT NOT NULL DEFAULT 'human',  -- human / refine
    created_at REAL NOT NULL DEFAULT (unixepoch())
);

-- The rule changes the refinement service proposes. A human applies them; never automatic.
CREATE TABLE IF NOT EXISTS pending_rule_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hunt_id TEXT REFERENCES hunts (id),
    proposed_yaml TEXT NOT NULL,
    diff_summary TEXT DEFAULT '',
    affected_listings INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending / applied / discarded
    created_at REAL NOT NULL DEFAULT (unixepoch()),
    applied_at REAL
);
CREATE INDEX IF NOT EXISTS idx_pending_rule_changes_hunt ON pending_rule_changes (hunt_id);
CREATE INDEX IF NOT EXISTS idx_pending_rule_changes_status ON pending_rule_changes (status);

-- The listings the user follows.
CREATE TABLE IF NOT EXISTS watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER NOT NULL REFERENCES listings (id) ON DELETE CASCADE,
    hunt_id TEXT REFERENCES hunts (id),
    note TEXT DEFAULT '',
    added_at REAL NOT NULL DEFAULT (unixepoch()),
    alert_on_price_drop INTEGER NOT NULL DEFAULT 1,
    alert_on_end INTEGER NOT NULL DEFAULT 1,
    alerted_price_drop_at REAL,
    alerted_end_at REAL,
    UNIQUE (listing_id)
);
CREATE INDEX IF NOT EXISTS idx_watchlist_hunt ON watchlist (hunt_id);

-- The state of each source: one row per source, updated.
CREATE TABLE IF NOT EXISTS source_health (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL DEFAULT 'unknown',
    -- NULL means "not applicable" (a source that needs no session)
    session_valid INTEGER,
    session_checked_at REAL,
    message TEXT DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_success_at REAL,
    last_attempt_at REAL,
    updated_at REAL NOT NULL DEFAULT (unixepoch())
);

-- The runs: what each search of each source did.
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    hunt_id TEXT REFERENCES hunts (id),
    source_id TEXT NOT NULL,
    search_id TEXT DEFAULT '',
    run_token TEXT DEFAULT '',
    started_at REAL NOT NULL DEFAULT (unixepoch()),
    finished_at REAL,
    status TEXT NOT NULL DEFAULT 'running',  -- running / ok / partial / failed / legacy
    listings_seen INTEGER NOT NULL DEFAULT 0,
    listings_new INTEGER NOT NULL DEFAULT 0,
    listings_filtered INTEGER NOT NULL DEFAULT 0,
    ai_calls INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    error_kind TEXT DEFAULT '',
    error_detail TEXT DEFAULT '',
    raw TEXT DEFAULT '{}'  -- JSON
);
CREATE INDEX IF NOT EXISTS idx_runs_source_started ON runs (source_id, started_at);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs (status);
CREATE INDEX IF NOT EXISTS idx_rhunts_hunt ON runs (hunt_id);

-- The map from a legacy items.id to the listing it became, so a bookmark still resolves.
CREATE TABLE IF NOT EXISTS legacy_id_map (
    legacy_item_id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL REFERENCES listings (id) ON DELETE CASCADE,
    legacy_url TEXT DEFAULT '',
    imported_at REAL NOT NULL DEFAULT (unixepoch())
);