"""The runs of the engine: one search of one source, and what it cost.

The engine does not thread a "run id" through every job. It uses the **run token** the
scheduler already gives every search (``QueueEntry.run``, a uuid): the token is the same
for every job of one search, so it is the natural name of a run.

The run itself is a row in the product schema's ``runs`` table. It holds the counters of
the run: the listings it saw, the calls the AI was given, the tokens those calls used and
what they cost. The token of the run is kept in the store's shared state, so that a later
stage finds the run without a change to every payload:

* the ``search`` stage **starts** the run and remembers its id under the token;
* the stages that call the AI **add** what those calls used to the run;
* the run is **finished** when the search has no more work to do.

None of this is allowed to break a search: every write here is best effort. The history is
worth having, but a search is worth more.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional

from ..utils import RunCounters
from .records import EngineRecords

if TYPE_CHECKING:  # pragma: no cover
    from .engine import Engine
    from .tenant import Tenant

__all__ = ["RunTracker", "run_state_key"]


def run_state_key(tenant: str, run_token: str) -> str:
    """The state key under which the run of a search is kept."""
    return f"run/{tenant}/{run_token}"


class RunTracker:
    """The run of a search: started, counted, finished.

    The tracker is cheap and short-lived: the run's state lives in the store, so that
    every stage of the search sees the same run.

    The counters of the run live in the product table (``runs``), which is where they are
    read from later. The store's state holds only what the table cannot: the id of the
    run and the listings it found.
    """

    def __init__(self, engine: "Engine", tenant: "Tenant") -> None:
        self.engine = engine
        self.tenant = tenant
        # the token of the run being tracked; the tracker is told which run it is
        self._token = ""

    @property
    def records(self) -> Optional[EngineRecords]:
        """The records of the engine, when the store holds the product tables."""
        return self.engine.records

    def track(self, run_token: str) -> "RunTracker":
        """Track the run of this token."""
        self._token = run_token
        return self

    @property
    def token(self) -> str:
        """The token of the run being tracked."""
        return self._token

    # --- the state of the run -----------------------------------------------------------------

    def _state(self) -> Dict[str, Any]:
        """What is known of the run: its id and the listings it found."""
        found = self.tenant.store.state_get(run_state_key(self.tenant.name, self._token))
        if not isinstance(found, dict):
            return {}
        return found

    def _save(self, state: Dict[str, Any]) -> None:
        self.tenant.store.state_set(run_state_key(self.tenant.name, self._token), state)

    def run_id(self) -> Optional[int]:
        """The id of the run of this token, when it was started."""
        found = self._state().get("run_id")
        if isinstance(found, int):
            return found
        return None

    def listings(self) -> RunCounters:
        """The listings the run found."""
        return RunCounters.from_dict(self._state().get("listings") or {})

    # --- starting ----------------------------------------------------------------------------

    def start(self, *, source_id: str, search_id: str = "") -> Optional[int]:
        """Begin the run of a search; None when there is nowhere to write it.

        The id of the run is kept under the run token, so that the later stages find it.
        """
        records = self.records
        if records is None:
            return None
        started = records.start_run(
            source_id=source_id,
            hunt_id=self.tenant.name,
            search_id=search_id,
            run_token=self._token,
        )
        if started is None:
            return None
        run_id = int(started["id"])
        self._save({"run_id": run_id, "listings": RunCounters().to_dict()})
        return run_id

    # --- the counters -------------------------------------------------------------------------

    def add_ai_usage(self, tokens_in: int, tokens_out: int) -> None:
        """Add what one call to the AI used to the run.

        The tokens are counted in the run's own row, so that the run says what the AI
        cost even when the search is interrupted.
        """
        records = self.records
        run_id = self.run_id()
        if records is None or run_id is None:
            return
        records.add_ai_usage(run_id, tokens_in, tokens_out)

    def add_listings(self, seen: int = 0, new: int = 0, filtered: int = 0) -> None:
        """Add what the run found to its counters."""
        state = self._state()
        if not state:
            return
        listings = RunCounters.from_dict(state.get("listings") or {})
        listings.add_listings(seen=seen, new=new, filtered=filtered)
        state["listings"] = listings.to_dict()
        self._save(state)

    def add_cost(self, amount: float) -> None:
        """Add what a call to the AI cost to the run."""
        records = self.records
        run_id = self.run_id()
        if records is None or run_id is None:
            return
        records.add_ai_cost(run_id, amount)

    # --- finishing ----------------------------------------------------------------------------

    def finish(self, *, status: str = "ok", error_kind: str = "", error_detail: str = "") -> None:
        """End the run, with what it saw and what it cost.

        The AI usage is already counted in the run's row; only the listings and the cost
        are added here.
        """
        records = self.records
        state = self._state()
        run_id = state.get("run_id")
        if records is not None and isinstance(run_id, int):
            records.finish_run(
                run_id,
                self.listings(),
                status=status,
                error_kind=error_kind,
                error_detail=error_detail,
            )
        self.tenant.store.state_delete(run_state_key(self.tenant.name, self._token))

    # --- the work of the run ------------------------------------------------------------------

    def pending(self, stage: str = "") -> int:
        """How many jobs of this run are still unfinished.

        The job that asks (``stage``) is not counted: it is being done now, and the run
        cannot be over while it is still working. The other jobs of the same stage are
        counted: the run is over when the last of them is done.
        """
        count = 0
        for name in ("seen", "quick", "details", "full", "evaluate", "evaluate_batch", "decide"):
            if name == stage:
                # the jobs of this stage that are not the one asking: the queue holds the
                # other listings of the run
                count += (
                    self.engine.store.queue_count(name, tenant=self.tenant.name, run=self._token)
                    - 1
                )
                continue
            count += self.engine.store.queue_count(name, tenant=self.tenant.name, run=self._token)
        return max(0, count)
