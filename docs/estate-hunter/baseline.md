# estate-hunter fork: baseline

This fork (`faultoverload/aimm-core`) is the engine of estate-hunter v2. Fork `main` tracks upstream
`BoPeng/aimm-core:main`; our work lives on `estate-hunter/<topic>` branches that merge into the
`estate-hunter/integration` branch.

## Upstream baseline (unmodified)

- Commit: `f0bc144` (aimm-core 0.1.6, upstream PR #17).
- Command: `uv run --python 3.12 --group dev pytest -q`
- Result: **718 passed** in about 13 s (host: ai-host, aarch64, Python 3.12.x via uv).
- Upstream CI matrix: Python 3.10, 3.11, 3.12 on ubuntu and macos; lint = ruff, black 24.10.0, mypy.

## Deployment target (bigballs), read-only probe on 2026-12-26

- Architecture: `x86_64`, 8 cores, 64 GB RAM (about 27 GB available), 430 GB free on `/`.
- The engine image is built on bigballs by Komodo, so tests run on ai-host (aarch64) say nothing
  about amd64 wheels: the Komodo build is the amd64 check.

## Rule for every topic branch

The upstream tests must still pass (718 at this commit) plus the new tests of the topic.

## The product schema and what came after it

- PR #5 (the schema, the migrations and the repository) merged: the product tables are
  `hunts`, `listings`, `verdicts`, `user_actions`, `taste_rule_versions`,
  `pending_rule_changes`, `watchlist`, `source_health`, `runs` and `legacy_id_map`.
- PR #8 (the local image storage, the refinement service, the retention hook and the legacy
  importer) merged as `dcbe4f6`.

The suite on `estate-hunter/integration` after PR #8: **955 passed** (847 before it, on
`874bbf5`). The count in the card briefs (751) is older than the merged PRs.

Two mypy errors are **pre-existing** on the integration head and are not ours:
`tests/test_ai_failure_policy.py` lines 126 and 133 (`search_phrases` given as a string).
They came with the AI-failure-policy PR. The two `tests/mail/` files that `black --check`
flags are pre-existing too.
