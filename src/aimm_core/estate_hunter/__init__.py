"""The estate-hunter product model: the engine's own tables, beside its core ones.

The product tables (``hunts``, ``listings``, ``verdicts``, ``user_actions``, the rule tables,
``watchlist``, ``source_health``, ``runs``) hold what the estate-hunter product is about, where
aimm's own ``evaluations`` table holds one row per listing and item, with no history, no user
actions and no rules.

The engine writes these tables; the viewer reads them through the API, read-only. They live in
the same SQLite file as aimm's own tables (A1 section 4.1): WAL allows one writer and many
readers, and one file keeps one backup and one retention story.

What is in here:

* :mod:`~aimm_core.estate_hunter.migrations` - the schema and its versions;
* :mod:`~aimm_core.estate_hunter.repository` - how the tables are written and read;
* :mod:`~aimm_core.estate_hunter.images` - the local copies of the photos;
* :mod:`~aimm_core.estate_hunter.refine` - the refinement service;
* :mod:`~aimm_core.estate_hunter.retention` - what is too old, and what is not;
* :mod:`~aimm_core.estate_hunter.importer` - the one-off import of the legacy database.
"""

from __future__ import annotations

from .migrations import (
    CURRENT_VERSION,
    MIGRATIONS,
    apply_migrations,
    current_version,
    product_tables,
    schema_path,
)

__all__ = [
    "CURRENT_VERSION",
    "MIGRATIONS",
    "apply_migrations",
    "current_version",
    "product_tables",
    "schema_path",
]
