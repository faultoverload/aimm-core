"""The repository, seen by the API: one at a time.

The API is served by several threads at once (the web app asks for a page of listings
while the engine writes a new one), and they all share one SQLite connection - the
engine's own, so that the engine stays the only writer of the file.

A SQLite connection is not safe to use from several threads at the same time, so the
calls are made one after another, under a lock. The engine's store does the same (see
``aimm_core.store.sqlite``): the lock is held for the length of a call, never for the
length of a request, so that a slow query does not hold up the whole API.

The WAL mode of the database is what lets the readers run beside the writer: a reader
sees the last committed state and never blocks the writer, and the writer never blocks
a reader.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional

from ..estate_hunter.repository import Repository

__all__ = ["LockedRepository"]


class LockedRepository:
    """The repository, with its calls made one at a time.

    Every method of the repository is available, under the lock. The methods that the
    API uses are written out; the others are reached through ``__getattr__``.
    """

    def __init__(self, repository: Repository) -> None:
        self._repository = repository
        self._lock = threading.RLock()

    @property
    def conn(self) -> Any:
        """The connection, for the few places that need it (the health check)."""
        return self._repository.conn

    def __getattr__(self, name: str) -> Callable[..., Any]:
        """Every other method of the repository, under the lock."""
        if name.startswith("_"):
            raise AttributeError(name)
        method = getattr(self._repository, name)
        if not callable(method):
            return method

        def locked(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return method(*args, **kwargs)

        locked.__name__ = name
        locked.__doc__ = method.__doc__
        return locked

    # --- the methods the API calls on every request ---------------------------------------

    def list_listings(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """The listings, newest seen first, filtered."""
        with self._lock:
            return self._repository.list_listings(**kwargs)

    def count_listings(self, **kwargs: Any) -> int:
        """How many listings a hunt has."""
        with self._lock:
            return self._repository.count_listings(**kwargs)

    def get_listing(self, listing_id: int) -> Optional[Dict[str, Any]]:
        """A listing by its id."""
        with self._lock:
            return self._repository.get_listing(listing_id)

    def get_listing_by_identity(
        self, source_id: str, source_listing_id: str
    ) -> Optional[Dict[str, Any]]:
        """A listing by its source and native id."""
        with self._lock:
            return self._repository.get_listing_by_identity(source_id, source_listing_id)

    def latest_verdict(self, listing_id: int) -> Optional[Dict[str, Any]]:
        """The newest verdict about a listing."""
        with self._lock:
            return self._repository.latest_verdict(listing_id)

    def duplicates_of(self, listing_id: int) -> List[Dict[str, Any]]:
        """The other listings of the same item."""
        with self._lock:
            return self._repository.duplicates_of(listing_id)

    def list_hunts(self) -> List[Dict[str, Any]]:
        """The hunts."""
        with self._lock:
            return self._repository.list_hunts()

    def get_hunt(self, hunt_id: str) -> Optional[Dict[str, Any]]:
        """A hunt by its id."""
        with self._lock:
            return self._repository.get_hunt(hunt_id)

    def add_hunt(self, hunt_id: str, name: str, **kwargs: Any) -> Dict[str, Any]:
        """Add a hunt, or update the one with that id."""
        with self._lock:
            return self._repository.add_hunt(hunt_id, name, **kwargs)

    def list_user_actions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """The user's actions."""
        with self._lock:
            return self._repository.list_user_actions(**kwargs)

    def add_user_action(self, **kwargs: Any) -> Dict[str, Any]:
        """Record what the user did with a listing."""
        with self._lock:
            return self._repository.add_user_action(**kwargs)

    def list_watchlist(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """The listings the user follows."""
        with self._lock:
            return self._repository.list_watchlist(**kwargs)

    def watch(self, listing_id: int, **kwargs: Any) -> Dict[str, Any]:
        """Follow a listing."""
        with self._lock:
            return self._repository.watch(listing_id, **kwargs)

    def unwatch(self, listing_id: int) -> bool:
        """Stop following a listing."""
        with self._lock:
            return self._repository.unwatch(listing_id)

    def list_rule_versions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """The versions of the taste rules."""
        with self._lock:
            return self._repository.list_rule_versions(**kwargs)

    def get_rule_version(self, version: int) -> Optional[Dict[str, Any]]:
        """A version of the rules by its number."""
        with self._lock:
            return self._repository.get_rule_version(version)

    def current_rule_version(self) -> int:
        """The number of the newest version of the rules."""
        with self._lock:
            return self._repository.current_rule_version()

    def add_rule_version(self, **kwargs: Any) -> int:
        """Keep a new version of the taste rules."""
        with self._lock:
            return self._repository.add_rule_version(**kwargs)

    def list_pending_changes(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """The proposed changes of the rules."""
        with self._lock:
            return self._repository.list_pending_changes(**kwargs)

    def add_pending_change(self, **kwargs: Any) -> Dict[str, Any]:
        """Record a proposed change of the rules."""
        with self._lock:
            return self._repository.add_pending_change(**kwargs)

    def apply_pending_change(self, change_id: int) -> bool:
        """Mark a proposed change as applied."""
        with self._lock:
            return self._repository.apply_pending_change(change_id)

    def discard_pending_change(self, change_id: int) -> bool:
        """Mark a proposed change as discarded."""
        with self._lock:
            return self._repository.discard_pending_change(change_id)

    def list_source_health(self) -> List[Dict[str, Any]]:
        """The state of every source."""
        with self._lock:
            return self._repository.list_source_health()

    def get_source_health(self, source_id: str) -> Optional[Dict[str, Any]]:
        """The state of one source."""
        with self._lock:
            return self._repository.get_source_health(source_id)

    def list_runs(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """The runs, newest first."""
        with self._lock:
            return self._repository.list_runs(**kwargs)

    def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        """A run by its id."""
        with self._lock:
            return self._repository.get_run(run_id)
