"""The engine's writes into the run history and the health of the sources.

The engine keeps two kinds of records about its own work:

* the **runs**: what each search of each source saw and cost;
* the **health of the sources**: whether a source is working, or whether its session
  expired at 03:14.

Both live in the product tables (``runs`` and ``source_health``), which the product schema
owns. :class:`EngineRecords` is the engine's seam onto them: it takes the repository the
store offers and gives the pipeline plain calls.

A store that has no product tables (a store other than SQLite, or a database whose
migrations have not run) has **no records**: the engine keeps working and simply keeps no
history. The pipeline therefore treats the records as optional everywhere.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..estate_hunter.records import RunRecorder, SourceHealthState, SourceHealthWriter
from ..estate_hunter.repository import Repository
from ..utils import RunCounters

__all__ = [
    "EngineRecords",
    "SourceHealthState",
]


class EngineRecords:
    """The run history and the source health, as the engine writes them."""

    def __init__(self, repository: Repository) -> None:
        self.repository = repository
        self.runs = RunRecorder(repository)
        self.health = SourceHealthWriter(repository)

    @classmethod
    def for_store(cls, store: Any) -> Optional["EngineRecords"]:
        """The records of a store, or None when the store has no product tables.

        A store that does not answer with a repository simply has no records; the engine
        does not fail over it.
        """
        if store is None:
            return None
        getter = getattr(store, "product_repository", None)
        if not callable(getter):
            return None
        try:
            repository = getter()
        except Exception:
            # a store that cannot answer has no records; it is not the engine's business
            return None
        if repository is None:
            return None
        return cls(repository)

    # --- the runs -----------------------------------------------------------------------------

    def start_run(
        self,
        *,
        source_id: str,
        hunt_id: Optional[str] = None,
        search_id: str = "",
        run_token: str = "",
        started_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Begin a run of one source; None when there are no records to write to."""
        try:
            return self.runs.start(
                source_id=source_id,
                hunt_id=hunt_id,
                search_id=search_id,
                run_token=run_token,
                started_at=started_at,
            )
        except Exception:
            # the history is never worth breaking a search over
            return None

    def add_ai_usage(self, run_id: int, tokens_in: int, tokens_out: int) -> None:
        """Add what one call to the AI used to a run."""
        try:
            self.runs.add_usage(run_id, tokens_in, tokens_out)
        except Exception:
            pass

    def add_ai_cost(self, run_id: int, amount: float) -> None:
        """Add what one call to the AI cost to a run."""
        try:
            self.runs.add_cost(run_id, amount)
        except Exception:
            pass

    def finish_run(
        self,
        run_id: int,
        counters: Optional[RunCounters] = None,
        *,
        status: str = "ok",
        error_kind: str = "",
        error_detail: str = "",
        finished_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """End a run; None when there is no such run."""
        try:
            return self.runs.finish(
                run_id,
                counters,
                status=status,
                error_kind=error_kind,
                error_detail=error_detail,
                finished_at=finished_at,
            )
        except Exception:
            return None

    def list_runs(self, **conditions: Any) -> List[Dict[str, Any]]:
        """The runs, newest first."""
        try:
            return self.runs.list(**conditions)
        except Exception:
            return []

    def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        """One run, by its id."""
        try:
            return self.runs.get(run_id)
        except Exception:
            return None

    # --- the health of the sources --------------------------------------------------------------

    def source_ok(self, source_id: str, *, message: str = "") -> None:
        """The source worked."""
        try:
            self.health.ok(source_id, message=message)
        except Exception:
            pass

    def source_failed(
        self,
        source_id: str,
        state: str = SourceHealthState.DEGRADED,
        *,
        message: str = "",
    ) -> None:
        """The source did not work; the state says how badly."""
        try:
            self.health.fail(source_id, state, message=message)
        except Exception:
            pass

    def source_disabled(self, source_id: str, *, message: str = "") -> None:
        """The source is switched off."""
        try:
            self.health.disabled(source_id, message=message)
        except Exception:
            pass

    def source_health(self) -> List[Dict[str, Any]]:
        """The state of every source."""
        try:
            return self.health.all()
        except Exception:
            return []
