"""Events published by the controller and its download runners.

Every event is a frozen dataclass so a consumer can hold it without copying.  The bus is
a plain :class:`queue.Queue`: any thread may publish, and the Tk main thread drains it on
an ``after()`` tick.  No consumer ever blocks a producer.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Progress:
    """A throughput/progress sample for one download."""

    download_id: str
    downloaded: int
    total: int | None
    speed: float
    active_workers: int = 0
    elapsed: float = 0.0
    # Segment counts for VOD stream (HLS/DASH) downloads; None otherwise.
    # Additive: existing producers and consumers are unaffected.
    segments_done: int | None = None
    segments_total: int | None = None


@dataclass(frozen=True, slots=True)
class StateChanged:
    """The download's lifecycle state changed (queued/active/paused/...)."""

    download_id: str
    state: str


@dataclass(frozen=True, slots=True)
class Finished:
    """The download completed and the part file was atomically renamed."""

    download_id: str
    path: str
    size: int
    sha256: str
    elapsed: float
    fetched_bytes: int = 0


@dataclass(frozen=True, slots=True)
class Failed:
    """The download stopped with an error."""

    download_id: str
    message: str


@dataclass(frozen=True, slots=True)
class LogLine:
    """A short technical message for the status bar."""

    message: str
    download_id: str | None = None


Event = Progress | StateChanged | Finished | Failed | LogLine


class EventBus:
    """Thread-safe single-producer/multi-consumer queue of :data:`Event` objects."""

    def __init__(self) -> None:
        self._queue: queue.Queue[Event] = queue.Queue()
        self._closed = False

    def publish(self, event: Event) -> None:
        """Enqueue *event*; silently ignored after :meth:`close`."""
        if not self._closed:
            self._queue.put(event)

    def poll(self, limit: int = 500) -> list[Event]:
        """Return up to *limit* queued events without blocking."""
        events: list[Event] = []
        for _ in range(max(0, limit)):
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return events

    def close(self) -> None:
        """Stop accepting events.  Already queued events stay readable."""
        self._closed = True

    def __len__(self) -> int:
        return self._queue.qsize()


__all__ = [
    "Event",
    "EventBus",
    "Failed",
    "Finished",
    "LogLine",
    "Progress",
    "StateChanged",
]
