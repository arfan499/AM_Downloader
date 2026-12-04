"""Application layer: commands in, events out, persistence owned by one thread.

Nothing in :mod:`amdownloader.app` imports tkinter.  The UI layer depends on this package;
this package never depends on the UI, so the controller and the settings can be exercised
headlessly.
"""

from __future__ import annotations

__all__: list[str] = []
