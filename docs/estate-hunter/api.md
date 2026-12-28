# The engine's API (`/api/v1`)

The engine owns the database. The web app (the viewer) must not read the engine's SQLite
file: two writers corrupt a database. So everything the viewer shows comes through this
API, and the JSON it returns is the same the viewer reads today — the viewer becomes a
client swap, not a rewrite.

This is the reference of the contract. The plan it implements is
`estate-hunter-v2-architecture.md` section 4.4 (the REST contract) and section 3(f)
(why the API replaces the direct read).

## Where it runs

The API runs **inside the engine process**, on a port of the internal Docker network
only. There is no Traefik route to it and no port published to the host. The web app is
the only thing that talks to it.

| Environment variable | Default | What it does |
|---|---|---|
| `AIMM_API_PORT` | `8787` | the port the API listens on. `0` (or an empty value) turns the API off |
| `AIMM_API_HOST` | `0.0.0.0` | the address it listens on |
| `AIMM_API_TOKEN_PATH` | `/run/secrets/engine-token` | where the service token lives |
| `AIMM_ENGINE_TOKEN` | — | the token itself, for a local run without a secret file |

The API is mounted by the engine when it starts (`aimm run`), over the engine's own
database connection, so that the engine stays the only writer of the file.

## The service token

Every endpoint needs `Authorization: Bearer <engine-token>`, except `GET
/api/v1/health` (the compose healthcheck hits it, and it must answer without a secret).

The token lives in a file, mode `0600`, mounted at `/run/secrets/engine-token`. The API
reads it **once**, when it starts, and keeps it in memory. The comparison is
**constant time** (`hmac.compare_digest`), so the time the answer takes does not say how
much of the token was right.

A token file that is missing, empty, or readable by others is **not** a token: the API
refuses every request but the health check and says why in the error message. A secret
in a world-readable file is a secret in every process on the machine.

## Errors

Every failure has the same shape:

```json
{"error": {"code": "not_found", "message": "There is no listing peoples:nope.", "detail": null}}
```

| Code | Status | When |
|---|---|---|
| `not_found` | 404 | the thing is not there |
| `invalid_request` | 400 | the request is wrong (a bad number, a missing field, a body that is not JSON) |
| `unauthorized` | 401 | no token, a wrong token, or no token configured |
| `forbidden` | 403 | not used yet |
| `conflict` | 409 | the thing is already there (a hunt that exists, a change that is not pending) |
| `source_disabled` | 409 | a gated source is off |
| `login_required` | 409 | a human has to log in again |
| `rate_limited` | 429 | too many requests |
| `upstream_unavailable` | 503 | the database cannot be read |
| `internal` | 500 | a bug; the message says nothing about the internals |

## Lists and pages

Every list answers with `total`, `limit` and `offset`:

```json
{"total": 128, "limit": 50, "offset": 0, "items": [...]}
```

`limit` is 50 by default and 500 at most. `offset` below zero is zero. A limit that is
not a number is the default.

## The endpoints

### `GET /api/v1/health` — open

```json
{"ok": true, "status": "ok", "database": "found", "engine": "0.1.6"}
```

### `GET /api/v1/version`

```json
{"api_version": "v1", "engine_version": "0.1.6", "schema_version": 1,
 "hunts": [{"id": "estate-sale", "name": "Estate sale", ...}]}
```

### The hunts

| Route | What it does |
|---|---|
| `GET /api/v1/hunts` | the hunts, each with `counts` (`active`, `interest`, `watch`) |
| `POST /api/v1/hunts` | a new hunt: `{"id", "name", "max_price", "max_distance_miles", "home_zip", "threshold", "item", "tenant"}`. 201; 409 when the id is taken |
| `GET /api/v1/hunts/{id}` | one hunt |

### The listings

`GET /api/v1/listings` — a page of listings.

| Parameter | What it does |
|---|---|
| `q` | the words to look for, in the title and the description |
| `source` | one source (`peoples`, `jawa`, ...) |
| `hunt_id` | one hunt |
| `status` | one status (`active`, `ended`, `sold`, `won`) |
| `verdict` | one verdict (`INTEREST`, `MAYBE`, `SKIP`) |
| `price_min`, `price_max` | the price the listing may cost. A listing without a price is never under a ceiling: an unknown price must not slip through a filter |
| `distance_max` | how far away the listing may be |
| `ended` | `1` shows the auctions that are over; without it they are hidden |
| `sort` | `newest` (default), `ending`, `price_low`, `price_high` |
| `limit`, `offset` | the page |

A listing carries the fields the v2 viewer reads today, so that the viewer's templates
keep working:

```json
{
  "source": "peoples", "id": "peoples:LOT-4471",
  "title": "Used MacBook Pro 14 16GB 512GB",
  "price": "$1,150.00", "price_value": 1150.0,
  "url": "https://peoplesonlineauctions.com/LOT-4471",
  "image": "https://...", "images": ["https://..."],
  "location": "Fairfax, VA", "description": "...", "seller": "...",
  "stage": "INTEREST", "rating": 0.9, "reason": "...", "ai_comment": "...",
  "state": "active", "collected_at": 1764300000.0, "last_seen": 1764300600.0,
  "end_time": 1764303600.0, "ends_in": "1h 0m", "ended": false,
  "bid_count": 3, "distance_miles": 12.4, "pickup_address": "1 Main St",
  "extras": {"lot_number": "4471", ...},
  "listing_id": 42, "hunt_id": "estate-sale", "verdict": {...}
}
```

The identity of a listing is `"<source>:<native-id>"` (A1 rule 1). The native id of a
source may itself hold a colon, so the route takes the whole identity as one part.

| Route | What it does |
|---|---|
| `GET /api/v1/listings` | a page of listings |
| `GET /api/v1/listings/{source}:{id}` | one listing, with its `verdict`, its `actions`, its `watch` and the `duplicates` (the other listings of the same item) |

### What the user does with a listing

Every one of these writes to `user_actions` (never deleted — a correction about taste
outlives the listing) and answers **201** with the action.

| Route | Body | The action |
|---|---|---|
| `POST /api/v1/listings/{source}:{id}/thumbs` | `{"thumb": "up" \| "down" \| "maybe"}` | `interest`, `skip` or `maybe` |
| `POST /api/v1/listings/{source}:{id}/dismiss` | — | `ignore` |
| `POST /api/v1/listings/{source}:{id}/note` | `{"note": "call the seller"}` | `note` |
| `POST /api/v1/listings/{source}:{id}/watch` | `{"note", "alert_on_price_drop", "alert_on_end"}` | follows the listing |
| `DELETE /api/v1/listings/{source}:{id}/watch` | — | 204; stops following it |
| `GET /api/v1/watchlist` | `?hunt_id=` | the listings the user follows, each with its listing |

### The rules

| Route | What it does |
|---|---|
| `GET /api/v1/rules` | `{"current": 3, "versions": [{"version", "change_summary", "source", "created_at"}]}` |
| `GET /api/v1/rules/{version}` | one version, with its `content` (the YAML) |
| `POST /api/v1/rules` | a new version: `{"hunt_id", "content", "change_summary"}`. 201 `{"version": 4}` |
| `GET /api/v1/rules/pending` | the changes the refinement service proposes: `{"proposals": [...]}` |
| `POST /api/v1/rules/pending/{id}/approve` | applies it: 200 `{"version": 5}` |
| `POST /api/v1/rules/pending/{id}/reject` | drops it: 200 `{"status": "discarded"}` |

A proposed change becomes a version only when a human approves it. It is never applied
automatically.

### The sources and their health

| Route | What it does |
|---|---|
| `GET /api/v1/sources` | the sources, each with its `health` |
| `GET /api/v1/health/sources` | the health of every source: `{"sources": [{"id", "state", "session_valid", "message", "last_success_at", "consecutive_failures"}]}` |

A source that has never run has no row, and is not in the list. Its state is `unknown`
where it is known.

### The runs and the counters

| Route | What it does |
|---|---|
| `GET /api/v1/runs` | the run history: `?hunt_id=&source_id=&status=&since=&limit=` |
| `GET /api/v1/runs/{id}` | one run |
| `GET /api/v1/stats/tokens` | what the model cost: `?hunt_id=&days=7` → `{"days", "totals": {"calls", "tokens_in", "tokens_out", "cost_usd"}, "by_day", "by_source"}` |
| `GET /api/v1/stats/listings` | what the collectors found: `{"totals": {"seen", "new", "filtered"}, "by_source"}` |

### `GET /api/v1/events` — the run progress

A `text/event-stream`. The client reads it with an `EventSource` and gets the events as
they happen: a run started, a run finished, a listing was found, a source went bad.

```
event: run_started
data: {"event":"run_started","at":1764300000.0,"data":{"source_id":"peoples","run_id":42}}
```

The bus is in memory: an event published while nobody listens is lost. The `runs` table
is the durable history; the stream is the live view.

## How it is built

The API is a **WSGI application on the standard library** — `wsgiref` serves it, and the
tests call it directly (no socket, no port).

`aimm-core` is a library that the collectors, the importer and the command line tools
all import. It does not serve HTTP, and it does not pull a web framework into its
dependencies for one feature: `pyproject.toml` and `uv.lock` are untouched.

| Module | What it holds |
|---|---|
| `aimm_core/api/app.py` | the WSGI application, the routing, the server |
| `aimm_core/api/routes.py` | the routes, over the repository |
| `aimm_core/api/serializers.py` | the rows, as the JSON the frontend reads |
| `aimm_core/api/errors.py` | one shape for every failure |
| `aimm_core/api/auth.py` | the service token |
| `aimm_core/api/events.py` | the run progress, and the bus |
| `aimm_core/api/http.py` | the little HTTP layer the routes are built on |
| `aimm_core/api/repository.py` | the repository, with its calls made one at a time |
| `aimm_core/api/engine.py` | mounting the API on the engine |

**Reads and writes go through the repository** of the product schema
(`aimm_core.estate_hunter.repository`). The API writes no SQL of its own and defines no
schema of its own.

**One writer, one file.** The API uses the engine's own connection, and its calls are
made one at a time under a lock (the engine's store does the same). The WAL mode of the
database is what lets the readers run beside the writer: a reader sees the last
committed state and never blocks the writer.

## What is not here yet

These are in the plan and are **not** in this API yet. Each names the card that owns it.

| Missing | Why | Owner |
|---|---|---|
| the `sources` table (the enable switch, the legal and access gates) | the product schema has `source_health` but no `sources` table. `GET /api/v1/sources` answers with the sources that have run, and their health | the schema card |
| `POST /api/v1/sources/{id}/test`, `.../session` | a live probe of a source, and the credentials that go to the secret store | the source cards |
| `POST /api/v1/sources/{id}/run-now`, `POST /api/v1/searches/{id}/run` | "run now" (the frontend's gap G3) | the source cards |
| the `searches` table and its routes | what a hunt looks for, on a source | the schema card |
| `POST /api/v1/listings/{id}/verdict`, `GET /api/v1/verdicts` | the human verdict, and the verdicts as a list | the refinement card |
| `GET /api/v1/alerts`, `POST /api/v1/alerts/{id}/read` | the alerts that went out | the notify card |
| `GET /api/v1/images/{listing_id}/{n}` | serving the local copies of the images | the image card |
| `POST /api/v1/verdicts:batch` | bulk classifying (the frontend's gap G1) | the viewer card, as a proxy loop |
| `?ids=` on the listings | the frontend's gap G6 | the viewer card, as a proxy loop |

The frontend's gaps G1 to G15 are listed in `estate-hunter-v2-frontend.md` section 4;
the ones above are the ones this API does not answer yet.

## Tests

```
uv run --python 3.12 --group dev python -m pytest -q tests/estate_hunter/test_api.py tests/estate_hunter/test_api_server.py
```

* `test_api.py` — the routes, against a temporary database and a temporary token file:
  the token (missing, wrong, a prefix of the right one, another scheme, from the
  environment, from a file others may read), the health and the version, the listings
  and their filters and sorts, the pages, the user's actions, the hunts, the sources,
  the rules, the runs, the counters, the routing, and the read and write separation
  (two readers during a write, and many threads at once).
* `test_api_server.py` — the API over a real socket, and mounted on an engine.

No network is touched, and no real credential is used.
