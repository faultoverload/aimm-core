"""The run records and the source health: what the engine writes while it works.

The DDL of the ``runs`` and the ``source_health`` tables belongs to the **product schema**
(``aimm_core/estate_hunter/schema.sql``, applied by ``aimm_core.estate_hunter.migrations``).
This module is the engine's way of writing them:

* :class:`RunRecorder` starts a run, fills it with what the run saw and what the AI calls
  cost, and finishes it. The run is the history the card asks for: which source ran, when,
  how many listings it found, how many calls the AI was given, how many tokens those calls
  used and what they cost.
* :class:`SourceHealthWriter` writes the state of a source, so that the operator can see
  that a session expired at 03:14 without reading the log.

The two classes are the engine's seam onto the product tables. Everything that writes the
product tables goes through :class:`aimm_core.estate_hunter.repository.Repository`; these
classes only give the engine a shape it can call.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..utils import RunCounters
from .repository import Repository

__all__ = [
    "RunRecorder",
    "SourceHealthState",
    "SourceHealthWriter",
]


class SourceHealthState:
    """The states a source may be in.

    The card locks seven of them: ``ok``, ``degraded``, ``login_required``,
    ``markup_changed``, ``blocked``, ``disabled`` and ``unknown``. The schema card added
    two more, which fit between them: ``rate_limited`` and ``network_error``.

    The column is a free text column, so a state needs no migration; this list is the
    canonical set, and :meth:`is_valid` says whether a state is one of them.
    """

    OK = "ok"
    DEGRADED = "degraded"
    LOGIN_REQUIRED = "login_required"
    MARKUP_CHANGED = "markup_changed"
    BLOCKED = "blocked"
    DISABLED = "disabled"
    UNKNOWN = "unknown"
    RATE_LIMITED = "rate_limited"
    NETWORK_ERROR = "network_error"

    #: every state a source may be in
    ALL = (
        OK,
        DEGRADED,
        LOGIN_REQUIRED,
        MARKUP_CHANGED,
        BLOCKED,
        DISABLED,
        UNKNOWN,
        RATE_LIMITED,
        NETWORK_ERROR,
    )

    @classmethod
    def values(cls) -> List[str]:
        """Every state, in the order they are written down."""
        return list(cls.ALL)

    @classmethod
    def is_valid(cls, state: str) -> bool:
        """Whether a state is one of the known ones."""
        return state in cls.ALL


class SourceHealthWriter:
    """The state of the sources, written through the repository.

    A source that works is ``ok``; a source that fails counts its failures up, and a
    failure does not erase when the source last worked. A source that is switched off is
    ``disabled``, and one that never ran is ``unknown``.
    """

    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def _write(
        self,
        source_id: str,
        state: str,
        *,
        message: str = "",
        session_valid: Optional[bool] = None,
        error: bool = False,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not SourceHealthState.is_valid(state):
            raise ValueError(f"Unknown source health state: {state}")
        return self.repository.set_source_health(
            source_id,
            state=state,
            message=message,
            session_valid=session_valid,
            error=error,
            now=now,
        )

    def ok(
        self, source_id: str, *, message: str = "", session_valid: Optional[bool] = None
    ) -> None:
        """The source worked."""
        self._write(source_id, SourceHealthState.OK, message=message, session_valid=session_valid)

    def fail(
        self,
        source_id: str,
        state: str = SourceHealthState.DEGRADED,
        *,
        message: str = "",
        session_valid: Optional[bool] = None,
    ) -> None:
        """The source did not work; the state says how badly.

        The failure is counted up; the source is not blocked by this call.
        """
        self._write(
            source_id,
            state,
            message=message,
            session_valid=session_valid,
            error=True,
        )

    def disabled(self, source_id: str, *, message: str = "") -> None:
        """The source is switched off and is not tried."""
        self._write(source_id, SourceHealthState.DISABLED, message=message)

    def unknown(self, source_id: str, *, message: str = "") -> None:
        """The source has not run yet."""
        self._write(source_id, SourceHealthState.UNKNOWN, message=message)

    def all(self) -> List[Dict[str, Any]]:
        """The state of every source, by id."""
        return self.repository.list_source_health()


class RunRecorder:
    """The history of the runs: what each search of each source did and cost.

    A run is started when a search begins and finished when it is over. The counters are
    added while the run goes on (the AI usage is known as each call returns), so that a run
    that dies halfway still says what it had spent.
    """

    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def start(
        self,
        *,
        source_id: str,
        hunt_id: Optional[str] = None,
        search_id: str = "",
        run_token: str = "",
        started_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Begin a run of one source."""
        return self.repository.start_run(
            source_id=source_id,
            hunt_id=hunt_id,
            search_id=search_id,
            run_token=run_token,
            started_at=started_at,
        )

    def add_usage(self, run_id: int, tokens_in: int, tokens_out: int) -> None:
        """Add what one call to the AI used to a run that has not finished yet."""
        self.repository.conn.execute(
            """
            UPDATE runs SET
                ai_calls = ai_calls + 1,
                tokens_in = tokens_in + ?,
                tokens_out = tokens_out + ?
            WHERE id = ?
            """,
            (int(tokens_in or 0), int(tokens_out or 0), run_id),
        )
        self.repository.conn.commit()

    def add_cost(self, run_id: int, amount: float) -> None:
        """Add what one call to the AI cost to a run that has not finished yet."""
        self.repository.conn.execute(
            "UPDATE runs SET cost_usd = cost_usd + ? WHERE id = ?",
            (float(amount or 0.0), run_id),
        )
        self.repository.conn.commit()

    def finish(
        self,
        run_id: int,
        counters: Optional[RunCounters] = None,
        *,
        status: str = "ok",
        error_kind: str = "",
        error_detail: str = "",
        finished_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """End a run, with what it saw and what it cost.

        The counters are **added** to what the run already holds, so that the AI usage
        recorded while the run was going is not lost when it ends. A run that is finished
        twice therefore counts twice; the engine finishes a run once.
        """
        values = counters if counters is not None else RunCounters()
        stored = self.repository.get_run(run_id)
        seen = int(stored["listings_seen"]) if stored else 0
        new = int(stored["listings_new"]) if stored else 0
        filtered = int(stored["listings_filtered"]) if stored else 0
        calls = int(stored["ai_calls"]) if stored else 0
        tokens_in = int(stored["tokens_in"]) if stored else 0
        tokens_out = int(stored["tokens_out"]) if stored else 0
        cost = float(stored["cost_usd"]) if stored else 0.0
        return self.repository.finish_run(
            run_id,
            status=status,
            listings_seen=seen + values.listings_seen,
            listings_new=new + values.listings_new,
            listings_filtered=filtered + values.listings_filtered,
            ai_calls=calls + values.ai_calls,
            tokens_in=tokens_in + values.tokens_in,
            tokens_out=tokens_out + values.tokens_out,
            cost_usd=cost + values.cost_usd,
            error_kind=error_kind,
            error_detail=error_detail,
            finished_at=finished_at,
        )

    def list(
        self,
        *,
        hunt_id: Optional[str] = None,
        source_id: Optional[str] = None,
        status: Optional[str] = None,
        since: Optional[float] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """The runs, newest first."""
        return self.repository.list_runs(
            hunt_id=hunt_id,
            source_id=source_id,
            status=status,
            since=since,
            limit=limit,
        )

    def get(self, run_id: int) -> Optional[Dict[str, Any]]:
        """One run, by its id."""
        return self.repository.get_run(run_id)
