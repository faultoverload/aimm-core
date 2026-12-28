"""The run progress stream: what the SSE endpoint sends.

The frontend's RUNS screen wants to see a run start and finish without polling
(A1 section 4.4, ``GET /api/v1/events``). The engine writes that progress into the
``runs`` table; the stream carries the same events as they happen.

The bus is small on purpose: the engine process publishes to it, the SSE route reads
from it. It is in memory, so an event published while nobody listens is lost - the
``runs`` table is the durable history, the stream is the live view.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any, Dict, Iterator, List, Optional

__all__ = ["Event", "EventBus", "event_of"]

# how many events one subscriber may fall behind before the oldest are dropped
MAX_QUEUE = 256


class Event:
    """One thing that happened: a run started, a listing was found, a source went bad."""

    def __init__(
        self, kind: str, data: Optional[Dict[str, Any]] = None, *, at: Optional[float] = None
    ) -> None:
        self.kind = kind
        self.data = data or {}
        self.at = time.time() if at is None else at

    def payload(self) -> Dict[str, Any]:
        """The JSON of this event, the way the SSE stream sends it."""
        return {"event": self.kind, "at": self.at, "data": self.data}

    def sse(self) -> str:
        """This event, in the text/event-stream format."""
        body = json.dumps(self.payload(), separators=(",", ":"), default=str)
        return f"event: {self.kind}\ndata: {body}\n\n"


def event_of(kind: str, **data: Any) -> Event:
    """An event, made the short way."""
    return Event(kind, data)


class EventBus:
    """The events the engine publishes, and the subscribers that read them.

    Every subscriber has its own queue. A subscriber that is too slow loses its oldest
    events rather than holding up the engine.
    """

    def __init__(self, max_queue: int = MAX_QUEUE) -> None:
        self._lock = threading.Lock()
        self._subscribers: List["queue.Queue[Event]"] = []
        self._max_queue = max_queue
        self._history: List[Event] = []

    def publish(self, event: Event) -> None:
        """An event, to every subscriber."""
        with self._lock:
            self._history.append(event)
            del self._history[:-100]
            for subscriber in list(self._subscribers):
                try:
                    subscriber.put_nowait(event)
                except queue.Full:
                    # the subscriber is too slow: drop its oldest event
                    try:
                        subscriber.get_nowait()
                        subscriber.put_nowait(event)
                    except (queue.Empty, queue.Full):
                        pass

    def publish_event(self, kind: str, **data: Any) -> None:
        """An event, made and published in one call."""
        self.publish(event_of(kind, **data))

    def subscribe(self, *, timeout: float = 1.0) -> Iterator[Event]:
        """The events, one at a time, until the caller stops.

        The subscription ends when the caller breaks out of the loop or the generator is
        closed; the queue is thrown away with it.
        """
        mine: "queue.Queue[Event]" = queue.Queue(maxsize=self._max_queue)
        with self._lock:
            self._subscribers.append(mine)
        try:
            while True:
                try:
                    yield mine.get(timeout=timeout)
                except queue.Empty:
                    continue
        finally:
            with self._lock:
                if mine in self._subscribers:
                    self._subscribers.remove(mine)

    def recent(self, limit: int = 20) -> List[Event]:
        """The last few events, for a client that connects late."""
        with self._lock:
            return list(self._history[-limit:])
