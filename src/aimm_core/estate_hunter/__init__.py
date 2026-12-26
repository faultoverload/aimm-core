"""The estate-hunter product model: the engine's own tables, beside its core ones.

The product tables (``hunts``, ``listings``, ``verdicts``, ``user_actions``, the rule tables,
``watchlist``, ``source_health``, ``runs``) hold what the estate-hunter product is about, where
aimm's own ``evaluations`` table holds one row per listing and item, with no history, no user
actions and no rules.

The engine writes these tables; the viewer reads them through the API, read-only. They live in
the same SQLite file as aimm's own tables (A1 section 4.1): WAL allows one writer and many
readers, and one file keeps one backup and one retention story.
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
<<<<<<< HEAD
]
=======
]
>>>>>>> origin/estate-hunter/product-schema
