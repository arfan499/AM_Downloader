"""Controller command admission and shutdown ordering."""

from __future__ import annotations

import threading
import unittest

from amdownloader.app.controller import DownloadController
from amdownloader.app.events import EventBus


class ControllerLifecycleTests(unittest.TestCase):
    def test_add_racing_close_is_enqueued_before_shutdown_or_rejected(self) -> None:
        controller = DownloadController(EventBus())
        entered = threading.Event()
        release = threading.Event()
        original_put = controller._commands.put
        outcomes: list[str] = []
        close_entered = threading.Event()
        original_lock = controller._lifecycle_lock
        closer: threading.Thread | None = None

        class ObservedLock:
            def __enter__(self) -> None:
                if threading.current_thread() is closer:
                    close_entered.set()
                original_lock.acquire()

            def __exit__(self, *args: object) -> None:
                original_lock.release()

        controller._lifecycle_lock = ObservedLock()  # type: ignore[assignment]

        def paused_put(item: tuple[object, ...]) -> None:
            if item[0] == "add":
                entered.set()
                self.assertTrue(release.wait(2))
            original_put(item)

        controller._commands.put = paused_put  # type: ignore[method-assign]

        def add() -> None:
            try:
                controller.add("https://example.com/file")
                outcomes.append("accepted")
            except RuntimeError:
                outcomes.append("rejected")

        worker = threading.Thread(target=add)
        closed = threading.Event()
        closer = threading.Thread(target=lambda: (controller.close(), closed.set()))
        try:
            worker.start()
            self.assertTrue(entered.wait(2))
            closer.start()
            # close cannot enqueue its sentinel until the admitted add has entered the queue.
            self.assertTrue(close_entered.wait(2))
            self.assertFalse(closed.is_set())
        finally:
            release.set()
            if worker.ident is not None:
                worker.join(2)
            if closer.ident is not None:
                closer.join(2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(outcomes, ["accepted"])
        queued = list(controller._commands.queue)
        self.assertEqual([item[0] for item in queued], ["add", "shutdown"])

    def test_add_after_close_is_rejected(self) -> None:
        controller = DownloadController(EventBus())
        controller.close()
        with self.assertRaisesRegex(RuntimeError, "controller is closing"):
            controller.add("https://example.com/file")

    def test_start_after_close_is_rejected_without_starting_thread(self) -> None:
        controller = DownloadController(EventBus())
        controller.close()
        with self.assertRaisesRegex(RuntimeError, "controller is closed"):
            controller.start()
        self.assertIsNone(controller._thread)


if __name__ == "__main__":
    unittest.main()
