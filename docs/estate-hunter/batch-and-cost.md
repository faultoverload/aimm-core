# The batched evaluator, the token counters and the run history

How the estate-hunter hunt asks the AI about listings, what that costs, and what the engine
writes down about it.

- [The batch contract](#the-batch-contract)
- [The rubric](#the-rubric)
- [The counters](#the-counters)
- [The cost of a hunt](#the-cost-of-a-hunt)
- [The run history](#the-run-history)
- [The source health](#the-source-health)

## The batch contract

A plain aimm asks the AI about **one listing at a time**. Every request carries the whole
rubric, so the rubric's tokens are paid once per listing.

A batched evaluation asks about **several listings at once**: the rubric is sent once, and
the model answers with one verdict per listing. That is the difference between about 1,000
tokens per listing and about 120.

### What one batch is

A batch holds up to `batch_size` listings of the **same item in the same marketplace** — they
share the rubric and the threshold. Listings of different items are never judged together.

```toml
[ai.opencode]
provider = "openai"
base_url = "https://opencode.ai/zen/go/v1"
model = "deepseek-v4-pro"
api_key_var = "OPENCODE_GO_API_KEY"
batch_mode = "batched"
batch_size = 10
supports_batch = true
```

| Option | Default | What it is |
| --- | --- | --- |
| `batch_mode` | `per_listing` | `batched` asks about several listings at once; `per_listing` asks about one, as aimm always did |
| `batch_size` | `10` | how many listings one batch may hold; at most 50, whatever the config says |
| `supports_batch` | the backend's own answer | whether this service can answer for several listings at once |
| `cost_per_1k_input` | none | what 1,000 input tokens cost, in dollars |
| `cost_per_1k_output` | none | what 1,000 output tokens cost, in dollars |

`batch_mode = "per_listing"` is the default, so **a config that says nothing keeps working
exactly as it did**. A section must also say it can answer a batch at all: the service
must be able to take a batch, and the section must ask for one.

### The service must be able to take a batch

Whether a service can answer for several listings at once is the backend's answer: a
backend sets `supports_batch = True` when it can. A backend that does not is asked about
one listing at a time, and everything still works.

The hunt's AI is the OpenCode Go endpoint, reached through the OpenAI-compatible backend
of the upstream `aimm-openai` package. That package is not this fork's to change, and it
answers one listing at a time. So the **section answers for its backend**:
`supports_batch = true` says that this service can take a batch, whatever the backend's
own answer is. Without the option the backend's answer stands, and no other user's
config changes.

This is a seam, not a duplication: the batch contract (the prompt, the verdicts, the
reading of the answer) is the core's, and the rules that make a verdict (the rubric) are
the product's.

The key is read from the environment, never from the config file and never from git. The
section names the variable it is read from (`api_key_var`); the engine reads it when the
config is loaded. `api_key_var` and the provider's own `api_key_env` are two different
things: the first is the section's, the second belongs to the backend package.

### What one batch answers

The model is asked for a JSON array, one object per listing:

```json
[
  {"listing_id": "12345", "verdict": "INTEREST", "confidence": 0.9, "reasoning": "Solid oak desk."},
  {"listing_id": "12346", "verdict": "SKIP", "confidence": 0.2, "reasoning": "Particle board."}
]
```

| Field | What it is |
| --- | --- |
| `listing_id` | the id of the listing the verdict is about |
| `verdict` | `INTEREST`, `MAYBE` or `SKIP` |
| `confidence` | 0.0 to 1.0 |
| `reasoning` | one sentence |

### Nothing is lost

Text goes wrong, and the reader here is forgiving on purpose
(`aimm_core.batch.parse_batch_verdicts`):

- a markdown fence around the JSON is stripped;
- prose before or after the JSON is ignored;
- a JSON array, a JSON object with a `verdicts` key, and one object per line are all read;
- a trailing comma or a missing bracket is repaired;
- a verdict with an unknown word, a missing id or a broken confidence is dropped, not guessed.

**A listing the model did not answer for is not answered for.** The reader returns `None`
for it, and the pipeline asks about **that listing alone**, through the ordinary
`evaluate` stage. So a listing is never lost because the model answered badly, and it is
never rated as `SKIP` just because the answer was broken.

### The failure policy

A listing no AI service could rate is handled by the **AI failure policy**
(`ai_failure_policy`: `notify_all`, `notify_none` or `queue`), which is a policy of the
item or the marketplace — not of the batch. The batched stage does not decide it: a listing
the model did not answer for goes back to the ordinary `evaluate` stage, and that stage
applies the policy as it always did.

## The rubric

What a verdict means is the user's, not aimm's. `AIBackend.get_batch_rules()` returns it;
by default it returns nothing, and a product built on aimm (the estate-hunter collectors)
overrides it.

The estate-hunter rubric is the legacy app's `taste_rules.yaml`
(`faultoverload/estate-hunter`), ported into the collectors' own package
(`auction_core.taste_rules`), not into the core: it is one hunt's taste, not aimm's
business. The port keeps the file's shape — `preferences.include`, `preferences.exclude`
and `classification_guide` — and renders it as the rules of the batch prompt.

## The counters

The engine counts what the AI was told and what it answered, as the provider counted it.

| Counter | What it holds |
| --- | --- |
| `AI_INPUT_TOKENS` | the tokens the provider counted as sent |
| `AI_OUTPUT_TOKENS` | the tokens the provider counted as received |
| `AI_COST_USD` | what the tokens cost, in dollars |

The token counters are the provider's own count: a backend that does not report usage adds
nothing, and the counters stay at zero. The cost counter is **not** free of the provider's
help: a section that names no price cannot know what the tokens cost, so it counts the
tokens only. With `cost_per_1k_input` and `cost_per_1k_output` set, the cost is
`(tokens_in / 1000) * cost_per_1k_input + (tokens_out / 1000) * cost_per_1k_output`.

A cost is counted in **millionths of a dollar** (0.000001 USD), because a counter holds a
whole number and rounding a price down to a whole dollar would lose the whole point of
counting it. `Counter.cost()` and `Counter.cost_since()` give dollars.

The token and cost counters are kept **per minute** as well, so that a daily budget is read
from them: `cost_since(AI_COST_USD, since=midnight)` is what the day has cost so far.

## The cost of a hunt

A batch of 10 listings costs about what one listing costs in a plain aimm, and about a
tenth of what ten listings cost:

| | one listing at a time | ten listings in one request |
| --- | --- | --- |
| requests | 10 | 1 |
| rubric tokens sent | 10 times | once |
| about | 1,000 tokens per listing | 120 tokens per listing |

OpenCode Go is a flat-rate subscription, so the marginal cost of a token is zero and the
constraint is the subscription's usage quota. The counters still record the tokens, because
the quota is what has to be watched. A section that names the prices of its tokens counts
the dollars too.

## The run history

Every search of every source is a **run**, and the engine writes it down: when it started,
when it finished, what it saw, how many calls the AI was given, what those calls used and
what they cost.

The `runs` table is part of the **product schema**
(`aimm_core/estate_hunter/schema.sql`, applied by `aimm_core.estate_hunter.migrations`).
The engine writes it through `aimm_core.estate_hunter.records.RunRecorder`, which sits on
the repository of the product schema, so there is **no second DDL** for the runs.

| Column | What it holds |
| --- | --- |
| `hunt_id`, `source_id`, `search_id` | which search of which source |
| `run_token` | the token that ties the jobs of the run together |
| `started_at`, `finished_at` | when it ran |
| `status` | `running`, `ok`, `partial`, `failed`, `legacy` |
| `listings_seen`, `listings_new`, `listings_filtered` | what it saw |
| `ai_calls`, `tokens_in`, `tokens_out`, `cost_usd` | what the AI was given and what it cost |
| `error_kind`, `error_detail` | why it failed, when it did |
| `raw` | JSON, for whatever else the run wants to say |

`EngineRecords.list_runs()` reads them back, newest first.

## The source health

One row per source, updated: what state the source is in, so that the operator can see that
a session expired at 03:14 without reading the log.

| State | What it means |
| --- | --- |
| `ok` | the source works |
| `degraded` | it works, but not well (some listings are missing) |
| `login_required` | the session expired; it needs a login again |
| `markup_changed` | the page still answers, but its shape changed |
| `blocked` | the source refuses to answer |
| `disabled` | the source is switched off on purpose |
| `unknown` | nothing is known about it yet |
| `rate_limited` | it asks to slow down |
| `network_error` | it could not be reached |

The seven states the card locks are the first seven. The last two are the schema card's:
the column is a free text column, so a state needs no migration, and the list in
`aimm_core.estate_hunter.records.SourceHealthState` is the canonical set.

Like the runs, the `source_health` table is the product schema's; the engine writes it
through `SourceHealthWriter`.

### Who writes the health of a source

The **engine**, in the search stage: a source that is read without an error is `ok`, and
a page that fails says which state the source is in.

A collector says which state it is in **by the error it raises**: the error names a
`state` (`login_required`, `markup_changed`, `blocked`, `disabled`, `rate_limited`,
`network_error`). This is the collectors' own convention
(`auction_core.errors.CollectorError.state`), so the engine reads it without the
collectors' package being installed. An error that names no state is a **bug**, and a bug
leaves the source `degraded` — it does not name a state of its own.

The write is best effort: a source whose health cannot be written (a store without the
product tables) never breaks a search. The search goes on and simply keeps no history.
