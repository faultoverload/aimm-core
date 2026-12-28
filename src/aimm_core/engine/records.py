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

from logging import Logger
from typing import Any, Callable, Dict, List, Optional

from ..estate_hunter.records import RunRecorder, SourceHealthState, SourceHealthWriter
from ..estate_hunter.repository import Repository
from ..utils import RunCounters
from .products import ProductWriter

__all__ = [
    "EngineRecords",
    "SourceHealthState",
]


class EngineRecords:
    """The run history and the source health, as the engine writes them."""

    def __init__(self, repository: Repository, logger: Optional[Logger] = None) -> None:
        self.repository = repository
        self.runs = RunRecorder(repository)
        self.health = SourceHealthWriter(repository)
        # the listings the engine sees and the verdicts it reaches
        self.products = ProductWriter(repository, logger)
        # where a write that failed is said: a broken history is worth knowing about,
        # but it is never worth breaking a search over
        self.logger = logger

    def _failed(self, what: str, error: Exception) -> None:
        """Say that a write to the records did not work."""
        if self.logger is None:
            return
        self.logger.warning(f"Could not write the {what}: {error}")

    @classmethod
    def for_store(cls, store: Any, logger: Optional[Logger] = None) -> Optional["EngineRecords"]:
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
        return cls(repository, logger)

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
        except Exception as error:
            # the history is never worth breaking a search over
            self._failed("run", error)
            return None

    def add_ai_usage(self, run_id: int, tokens_in: int, tokens_out: int) -> None:
        """Add what one call to the AI used to a run."""
        try:
            self.runs.add_usage(run_id, tokens_in, tokens_out)
        except Exception as error:
            self._failed("token usage of a run", error)

    def add_ai_cost(self, run_id: int, amount: float) -> None:
        """Add what one call to the AI cost to a run."""
        try:
            self.runs.add_cost(run_id, amount)
        except Exception as error:
            self._failed("cost of a run", error)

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
        except Exception as error:
            self._failed("end of a run", error)
            return None

    def close_interrupted_runs(self, has_work: Callable[[Dict[str, Any]], bool]) -> int:
        """Close the runs a process that died left ``running``; the number closed.

        A run is only over when its search has no more work. A run that still has jobs in
        the queue (``has_work``) is being continued by this process, and it is left alone.
        The rest were cut off by a restart: they end as ``interrupted``, keeping the
        counters they had.
        """
        closed = 0
        try:
            for run in self.runs.list(status="running"):
                if has_work(run):
                    continue
                self.runs.repository.finish_run(
                    int(run["id"]),
                    status="interrupted",
                    listings_seen=int(run["listings_seen"]),
                    listings_new=int(run["listings_new"]),
                    listings_filtered=int(run["listings_filtered"]),
                    ai_calls=int(run["ai_calls"]),
                    tokens_in=int(run["tokens_in"]),
                    tokens_out=int(run["tokens_out"]),
                    cost_usd=float(run["cost_usd"]),
                    error_kind="interrupted",
                    error_detail="the engine stopped before the search was over",
                )
                closed += 1
        except Exception as error:
            self._failed("interrupted runs", error)
        return closed

    def list_runs(self, **conditions: Any) -> List[Dict[str, Any]]:
        """The runs, newest first."""
        try:
            return self.runs.list(**conditions)
        except Exception as error:
            self._failed("runs", error)
            return []

    def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        """One run, by its id."""
        try:
            return self.runs.get(run_id)
        except Exception as error:
            self._failed("a run", error)
            return None

    # --- the health of the sources --------------------------------------------------------------

    def source_ok(self, source_id: str, *, message: str = "") -> None:
        """The source worked."""
        try:
            self.health.ok(source_id, message=message)
        except Exception as error:
            self._failed("health of a source", error)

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
        except Exception as error:
            self._failed("health of a source", error)

    def source_disabled(self, source_id: str, *, message: str = "") -> None:
        """The source is switched off."""
        try:
            self.health.disabled(source_id, message=message)
        except Exception as error:
            self._failed("health of a source", error)

    def source_health(self) -> List[Dict[str, Any]]:
        """The state of every source."""
        try:
            return self.health.all()
        except Exception as error:
            self._failed("health of the sources", error)
            return []
