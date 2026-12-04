"""Drain the event bus on the Tk main thread.

Design rules:

* ``root.after(100)`` -- 10 ticks per second, whatever the download rate.
* At most 500 events per tick, so a flood cannot stall the loop.
* Progress events are coalesced to at most 10 updates/second per download (by keeping the
  newest sample for each id).  A 32-connection download therefore cannot flood the widget
  tree even if the engine emits faster than the tick.
* A non-progress event for an id first drops that id's pending progress sample, so a late
  progress cannot visually undo ``Finished`` or ``Failed``.
"""

from __future__ import annotations

import time
import tkinter as tk
from collections.abc import Callable

from amdownloader.app.events import Event, EventBus, Progress

Handler = Callable[[Event], None]

TICK_MS = 100
MAX_EVENTS_PER_TICK = 500
MIN_PROGRESS_INTERVAL = 0.09


class EventPump:
    """Periodic bus drain bound to one Tk widget (normally the root window)."""

    def __init__(self, root: tk.Misc, bus: EventBus, handler: Handler,
                 interval_ms: int = TICK_MS, max_events: int = MAX_EVENTS_PER_TICK,
                 min_progress_interval: float = MIN_PROGRESS_INTERVAL) -> None:
        self.root = root
        self.bus = bus
        self.handler = handler
        self.interval_ms = max(10, int(interval_ms))
        self.max_events = max(1, int(max_events))
        self.min_progress_interval = min_progress_interval
        self._pending_progress: dict[str, Progress] = {}
        self._last_progress: dict[str, float] = {}
        self._after_id: str | None = None
        self._stopped = False

    # -- scheduling --------------------------------------------------------

    def start(self) -> None:
        if self._stopped or self._after_id is not None:
            return
        self._after_id = self.root.after(self.interval_ms, self._tick)

    def stop(self) -> None:
        self._stopped = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:  # pragma: no cover - window already destroyed
                pass
            self._after_id = None

    def _tick(self) -> None:
        self._after_id = None
        if self._stopped:
            return
        self.pump_once()
        if not self._stopped:
            self._after_id = self.root.after(self.interval_ms, self._tick)

    # -- work --------------------------------------------------------------

    def pump_once(self) -> None:
        """Handle one batch: non-progress events now, newest progress per id at 10 Hz."""
        for event in self.bus.poll(self.max_events):
            if isinstance(event, Progress):
                self._pending_progress[event.download_id] = event
                continue
            download_id = getattr(event, "download_id", None)
            if download_id is not None:
                self._pending_progress.pop(download_id, None)
            self.handler(event)

        now = time.monotonic()
        for download_id, progress in list(self._pending_progress.items()):
            last = self._last_progress.get(download_id, 0.0)
            if now - last < self.min_progress_interval:
                continue
            self._last_progress[download_id] = now
            del self._pending_progress[download_id]
            self.handler(progress)

    def forget(self, download_id: str) -> None:
        """Drop any buffered sample for a removed download."""
        self._pending_progress.pop(download_id, None)
        self._last_progress.pop(download_id, None)


__all__ = ["EventPump", "MAX_EVENTS_PER_TICK", "MIN_PROGRESS_INTERVAL", "TICK_MS"]
