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
