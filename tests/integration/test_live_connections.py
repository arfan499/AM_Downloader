"""The controller must report live worker counts to the UI.

The GUI shows ``Conns`` as ``active/configured``. That number comes from
:class:`amdownloader.app.events.Progress.active_workers`, so this test proves the engine is
actually counted, not that a label renders. Without it the column silently reads ``0/8``
forever and nobody notices.
"""

from __future__ import annotations

import tempfile
import sys
import threading
import time
import traceback
import unittest
from pathlib import Path

from amdownloader.app.controller import DownloadController
from amdownloader.app.events import EventBus, Failed, Finished, Progress
from amdownloader.app.settings import Settings
from tools.testserver.server import ServerConfig, start_server
from amdownloader.util.paths import part_path


def _collect_failure_diagnostics(primary: str, sections, cleanup_actions):
    """Collect independent diagnostics and always attempt every cleanup action."""
    details: list[str] = [primary]
    cleanup_errors: list[str] = []
    for name, collect in sections:
        try:
            details.append(f"{name}: {collect()!r}")
        except Exception as exc:
            details.append(f"diagnostic collection failed: {name}: {exc!r}")
    for name, cleanup in cleanup_actions:
        try:
            cleanup()
        except Exception as exc:
            cleanup_errors.append(f"{name}: {exc!r}")
    return details, cleanup_errors


class LiveConnectionCountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        tmp_cleanup = {"done": False, "retained": False}

        def cleanup_tmp() -> None:
            if tmp_cleanup["done"] or tmp_cleanup["retained"]:
                return
            self.tmp.cleanup()
            tmp_cleanup["done"] = True

        self._tmp_cleanup_state = tmp_cleanup
        self.addCleanup(cleanup_tmp)

    def test_progress_reports_active_workers_during_a_download(self) -> None:
        # A throttled server keeps the transfer running long enough to sample it.
        config = ServerConfig(size=4 * 1024 * 1024, seed=5, per_conn_bps=256 * 1024)
        server = start_server(config)
        server_cleanup = {"done": False}

        def cleanup_server() -> None:
            if server_cleanup["done"]:
                return
            server.stop()
            server_cleanup["done"] = True

        self.addCleanup(cleanup_server)

        settings = Settings(default_folder=self.tmp.name, max_conns=4, max_concurrent=2)
        bus = EventBus()
        controller = DownloadController(bus=bus, settings=settings,
                                        db_path=Path(self.tmp.name) / "state.db")
        controller.start()
        controller_cleanup = {"done": False}

        def cleanup_controller() -> None:
            if controller_cleanup["done"]:
                return
            controller.close(5.0)
            controller_cleanup["done"] = True

        self.addCleanup(cleanup_controller)

        controller.add(server.url("/file.bin"), folder=self.tmp.name, conns=4)
        id_deadline = time.monotonic() + 5.0
        download_id: str | None = None
        while time.monotonic() < id_deadline and download_id is None:
            rows = controller.list()
            if rows:
                download_id = rows[-1].id
            else:
                time.sleep(0.01)
        self.assertIsNotNone(download_id, "controller did not publish queued download")
        assert download_id is not None
        destination = Path(self.tmp.name) / "file.bin"
        part = part_path(destination)

        peak = 0
        finished: Finished | None = None
        failures: list[Failed] = []
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and finished is None and not failures:
            for event in bus.poll():
                if isinstance(event, Progress) and event.download_id == download_id:
                    peak = max(peak, event.active_workers)
                elif isinstance(event, Finished) and event.download_id == download_id:
                    finished = event
                elif isinstance(event, Failed) and event.download_id == download_id:
                    failures.append(event)
            if finished is None and not failures:
                time.sleep(0.05)

        # On failure, inspect before asking the controller to stop.  If shutdown cannot
        # join a writer, retain its directory rather than letting TemporaryDirectory cleanup
        # delete a live writer's evidence or replace this assertion with WinError 32.
        if finished is None or failures or peak < 2:
            def snapshot_links():
                with controller._lock:
                    links = list(controller._links.values())
                result = []
                for link in links:
                    engine = link.engine
                    workers = engine._workers_snapshot() if engine is not None else []
                    result.append(
                        f"link id={link.id} state={link.state} running={link.running} "
                        f"thread={link.thread!r} engine={engine!r} workers={workers!r}")
                    for worker in workers:
                        conn = getattr(worker, "_conn", None)
                        result.append(
                            f"worker={worker!r} task={getattr(worker, '_task', None)!r} "
                            f"request={getattr(worker, '_request', None)!r} socket={conn!r}")
                return result

            def thread_stacks():
                frames = sys._current_frames()
                return [f"thread stack {thread.name} ({thread.ident}):\n" +
                        "".join(traceback.format_stack(frames[thread.ident]))
                        for thread in threading.enumerate()
                        if thread.name.startswith(("amdl-controller", "amdl-dl-", "amdl-worker-"))
                        and thread.ident in frames]

            active = "<unavailable>"
            def get_active():
                nonlocal active
                active = controller.list()
                return active

            details, cleanup_errors = _collect_failure_diagnostics(
                f"download failure: peak={peak}, finished={finished!r}, failures={failures!r}",
                [("links", snapshot_links), ("thread stacks", thread_stacks),
                 ("controller.list", get_active)],
                [("controller.close", cleanup_controller), ("server.stop", cleanup_server)])
            live = [thread for thread in threading.enumerate()
                    if thread.name.startswith("amdl-") and thread.is_alive()]
            retained = None
            if live:
                retained = self.tmp.name
                self._tmp_cleanup_state["retained"] = True
                self.tmp._finalizer.detach()
                cleanup_errors.append(
                    f"retained temporary directory {retained!r}; live threads={live!r}")
            self.fail(f"download diagnostics: active={active!r}; "
                      f"details={details!r}; cleanup={cleanup_errors!r}")

        self.assertGreaterEqual(
            peak, 2,
            f"expected the controller to report concurrent workers, peak was {peak}")
        self.assertFalse(failures, f"download failed: {failures!r}")
        self.assertIsNotNone(finished, "download did not emit Finished within 30 seconds")
        assert finished is not None
        self.assertTrue(destination.is_file(), f"destination missing: {destination}")
        self.assertEqual(destination.stat().st_size, config.size)
        self.assertFalse(part.exists(), f"part file remains: {part}")

    def test_diagnostic_collection_errors_do_not_skip_cleanup(self) -> None:
        calls = []

        def broken_snapshot():
            raise RuntimeError("snapshot broke")

        def broken_stacks():
            raise RuntimeError("stack broke")

        details, cleanup_errors = _collect_failure_diagnostics(
            "primary assertion", [("links", broken_snapshot), ("thread stacks", broken_stacks)],
            [("controller.close", lambda: calls.append("controller")),
             ("server.stop", lambda: calls.append("server"))])
        self.assertIn("primary assertion", details)
        self.assertTrue(any("links" in item and "snapshot broke" in item for item in details))
        self.assertTrue(any("thread stacks" in item and "stack broke" in item for item in details))
        self.assertEqual(calls, ["controller", "server"])
        self.assertEqual(cleanup_errors, [])



if __name__ == "__main__":
    unittest.main()
