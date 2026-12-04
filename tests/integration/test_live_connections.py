"""The controller must report live worker counts to the UI.

The GUI shows ``Conns`` as ``active/configured``. That number comes from
:class:`amdownloader.app.events.Progress.active_workers`, so this test proves the engine is
actually counted, not that a label renders. Without it the column silently reads ``0/8``
forever and nobody notices.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from amdownloader.app.controller import DownloadController
from amdownloader.app.events import EventBus, Progress
from amdownloader.app.settings import Settings
from tools.testserver.server import ServerConfig, start_server


class LiveConnectionCountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_progress_reports_active_workers_during_a_download(self) -> None:
        # A throttled server keeps the transfer running long enough to sample it.
        config = ServerConfig(size=4 * 1024 * 1024, seed=5, per_conn_bps=256 * 1024)
        server = start_server(config)
        self.addCleanup(server.stop)

        settings = Settings(default_folder=self.tmp.name, max_conns=4, max_concurrent=2)
        bus = EventBus()
        controller = DownloadController(bus=bus, settings=settings,
                                        db_path=Path(self.tmp.name) / "state.db")
        controller.start()
        self.addCleanup(controller.close, 5.0)

        controller.add(server.url("/file.bin"), folder=self.tmp.name, conns=4)

        peak = 0
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline and peak < 2:
            for event in bus.poll():
                if isinstance(event, Progress):
                    peak = max(peak, event.active_workers)
            if peak < 2:
                time.sleep(0.05)

        self.assertGreaterEqual(
            peak, 2,
            f"expected the controller to report concurrent workers, peak was {peak}")


if __name__ == "__main__":
    unittest.main()
