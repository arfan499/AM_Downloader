"""Controller command admission and shutdown ordering."""

from __future__ import annotations

import os
import queue
import threading
import time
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


class ControllerRateLimitTests(unittest.TestCase):
    """The GUI speed cap must reach the engine's EngineConfig as bytes/s."""

    def _config_for(self, max_speed_kbps: int) -> object:
        import tempfile
        from dataclasses import replace
        from pathlib import Path
        from unittest.mock import patch
        from amdownloader.app.controller import _Link
        from amdownloader.app.settings import Settings
        from amdownloader.engine.planner import DownloadPlan
        from amdownloader.store.repository import DownloadRecord

        controller = DownloadController(
            EventBus(), settings=replace(Settings(default_folder="x"),
                                         max_speed_kbps=max_speed_kbps))
        plan = DownloadPlan(size=1024, ranges_ok=True, etag=None, last_modified=None,
                           filename="f.bin", final_url="https://example.com/f.bin")
        record = DownloadRecord(
            id="dl-1", url="https://example.com/f.bin", final_path="", part_path="",
            size=1024, etag=None, last_modified=None, content_type=None, state="queued",
            conns=4)
        link = _Link(id="dl-1", record=record, folder=tempfile.mkdtemp(), filename=None,
                     conns=4, stop=threading.Event())
        captured: dict[str, object] = {}

        class FakeEngine:
            def __init__(self, config, *args, **kwargs):
                captured["config"] = config

            def run(self):
                return type("R", (), {"complete": False, "path": None, "total": 0})()

        with patch("amdownloader.app.controller.probe", return_value=plan), \
                patch("amdownloader.app.controller.DownloadEngine", FakeEngine):
            controller._runner_main(link)
        return captured["config"]

    def test_zero_cap_leaves_rate_limit_unlimited(self) -> None:
        config = self._config_for(0)
        self.assertIsNotNone(config, "the engine was never given a config")
        self.assertIsNone(config.rate_limit)

    def test_speed_cap_is_scaled_from_kilobytes_to_bytes_per_second(self) -> None:
        config = self._config_for(300)
        self.assertEqual(config.rate_limit, 307200)


class ControllerQueueCommandTests(unittest.TestCase):
    """Batch add, duplicate reporting, start-now / move / retry, and failure scrubbing.

    A wired controller without its thread: the database and repository are installed by
    hand and commands are pumped through ``_handle`` synchronously, so every assertion is
    about state, not timing.
    """

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-queue-")
        self.addCleanup(self._tmp.cleanup)
        settings = Settings(default_folder=self._tmp.name).normalized()
        db_path = os.path.join(self._tmp.name, "state.db")
        self.controller = DownloadController(EventBus(), settings=settings, db_path=db_path)
        self.controller._db = Database(db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)

    def _pump(self) -> None:
        """Run every queued command through the controller-thread handler, in order."""
        while True:
            try:
                item = self.controller._commands.get_nowait()
            except queue.Empty:
                return
            self.controller._handle(item)

    def test_add_many_queues_every_valid_line_in_order(self) -> None:
        urls = [f"https://example.com/f{i}.bin" for i in range(3)]
        reports = self.controller.add_many(urls)
        self.assertEqual([report.kind for report in reports], ["added"] * 3)
        self._pump()
        ids = list(self.controller._pending)
        self.assertEqual(len(ids), 3)
        views = {view.id: view for view in self.controller.list()}
        self.assertEqual([views[download_id].url for download_id in ids], urls)

    def test_add_many_reports_bad_lines_without_blocking_the_rest(self) -> None:
        reports = self.controller.add_many([
            "https://example.com/good1.bin", "not a url", "", "https://example.com/good2.bin"])
        # Blank lines are ignored silently; the bad line is reported but never stops the batch.
        self.assertEqual([report.kind for report in reports], ["added", "bad", "added"])
        self.assertEqual(reports[1].url, "not a url")
        self.assertTrue(reports[1].reason)
        self._pump()
        self.assertEqual(len(self.controller._links), 2)

    def test_add_many_caps_the_batch_at_max_batch(self) -> None:
        from amdownloader.app.controller import MAX_BATCH

        urls = [f"https://example.com/cap{i}.bin" for i in range(MAX_BATCH + 3)]
        reports = self.controller.add_many(urls)
        self.assertEqual(sum(1 for r in reports if r.kind == "added"), MAX_BATCH)
        self.assertEqual(sum(1 for r in reports if r.kind == "truncated"), 3)
        self._pump()
        self.assertEqual(len(self.controller._links), MAX_BATCH)

    def test_duplicate_url_reports_the_existing_download_id(self) -> None:
        url = "https://example.com/dup.bin"
        self.controller.add(url)
        self._pump()
        (original_id,) = list(self.controller._links)
        self.assertEqual(self.controller.take_add_results(), [])
        self.controller.add(url)
        self._pump()
        results = self.controller.take_add_results()
        self.assertEqual([result.kind for result in results], ["duplicate"])
        self.assertEqual(results[0].download_id, original_id)
        self.assertEqual(results[0].url, url)
        # Nothing was re-queued: one link, and the notice drains exactly once.
        self.assertEqual(len(self.controller._links), 1)
        self.assertEqual(self.controller.take_add_results(), [])

    def test_start_now_jumps_the_queue_and_pauses_the_newest_active(self) -> None:
        for name in ("a", "b", "c"):
            self.controller.add(f"https://example.com/sn-{name}.bin")
        self._pump()
        controller = self.controller
        controller._max_concurrent = 2
        ids = list(controller._pending)
        # Simulate the scheduler having started the first two (older first, so "b" is newest).
        started = []
        for download_id in ids[:2]:
            controller._start_counter += 1
            link = controller._links[download_id]
            link.started = controller._start_counter
            link.running = True
            link.state = "active"
            started.append(download_id)
        for download_id in started:
            controller._pending.remove(download_id)
        controller._handle(("start_now", ids[2]))
        self.assertEqual(controller._pending[0], ids[2])
        self.assertEqual(controller._links[started[1]].state, "paused")
        self.assertEqual(controller._links[started[0]].state, "active")
        self.assertEqual(controller._links[ids[2]].state, "queued")

    def test_move_reorders_both_the_pending_queue_and_the_rows(self) -> None:
        for name in ("x", "y", "z"):
            self.controller.add(f"https://example.com/mv-{name}.bin")
        self._pump()
        controller = self.controller
        first, second, third = list(controller._pending)
        self.assertEqual([view.id for view in controller.list()], [first, second, third])
        controller._handle(("move", second, -1))
        self.assertEqual(list(controller._pending), [second, first, third])
        self.assertEqual([view.id for view in controller.list()], [second, first, third])
        # Out of bounds and unknown ids are no-ops, never exceptions.
        controller._handle(("move", second, -1))
        self.assertEqual(list(controller._pending), [second, first, third])
        controller._handle(("move", "no-such-id", 1))
        self.assertEqual(list(controller._pending), [second, first, third])

    def test_retry_requeues_and_clears_the_stored_error(self) -> None:
        self.controller.add("https://example.com/rt.bin")
        self._pump()
        controller = self.controller
        (download_id,) = list(controller._links)
        controller._handle(("failed", download_id, "connection reset"))
        self.assertEqual(controller._views[download_id].state, "failed")
        self.assertIn("connection reset", controller._views[download_id].error)
        controller._handle(("retry", download_id))
        link = controller._links[download_id]
        self.assertEqual(link.state, "queued")
        self.assertIn(download_id, controller._pending)
        self.assertIsNone(link.record.error)
        self.assertIsNone(controller._views[download_id].error)
        stored = controller._repo.get_download(download_id)
        self.assertEqual(stored.state, "queued")
        self.assertIsNone(stored.error)

    def test_retry_ignores_rows_that_are_not_failed_or_canceled(self) -> None:
        self.controller.add("https://example.com/live.bin")
        self._pump()
        controller = self.controller
        (download_id,) = list(controller._links)
        pending_before = list(controller._pending)
        controller._handle(("retry", download_id))  # queued, not failed: no-op
        self.assertEqual(list(controller._pending), pending_before)

    def test_failure_message_never_carries_the_proxy_password(self) -> None:
        import tempfile
        from dataclasses import replace
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        tmp = tempfile.mkdtemp(prefix="amdl-scrub-")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        settings = replace(Settings(default_folder=tmp),
                           proxy="socks5://user@127.0.0.1:1080",
                           proxy_password="sup3r-secret").normalized()
        controller = DownloadController(EventBus(), settings=settings,
                                        db_path=os.path.join(tmp, "state.db"))
        controller._db = Database(os.path.join(tmp, "state.db"))
        self.addCleanup(controller._db.close)
        controller._repo = DownloadRepository(controller._db)
        controller.add("https://example.com/sc.bin")
        while True:
            try:
                item = controller._commands.get_nowait()
            except queue.Empty:
                break
            controller._handle(item)
        (download_id,) = list(controller._links)
        controller._handle(("failed", download_id,
                            "SOCKS5 auth rejected sup3r-secret for user"))
        view_error = controller._views[download_id].error
        stored_error = controller._repo.get_download(download_id).error
        self.assertNotIn("sup3r-secret", view_error)
        self.assertNotIn("sup3r-secret", stored_error)
        self.assertIn("***", view_error)
        self.assertIn("SOCKS5 auth rejected", view_error)


class ControllerSchedulingTests(unittest.TestCase):
    """Start-at scheduling, header profiles, segment pass-through and auto-organise.

    Same synchronous-pump fixture as ControllerQueueCommandTests, plus a stubbed
    ``_start`` so the scheduler is exercised without threads or network.
    """

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-sched-")
        self.addCleanup(self._tmp.cleanup)
        self.settings = Settings(default_folder=self._tmp.name).normalized()
        db_path = os.path.join(self._tmp.name, "state.db")
        self.controller = DownloadController(EventBus(), settings=self.settings,
                                             db_path=db_path)
        self.controller._db = Database(db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)
        self.started: list[str] = []

    def _stub_start(self) -> None:
        def fake_start(link):
            link.running = True
            link.state = "active"
            self.started.append(link.id)
        self.controller._start = fake_start

    def _pump(self) -> None:
        while True:
            try:
                item = self.controller._commands.get_nowait()
            except queue.Empty:
                return
            self.controller._handle(item)

    # -- start-at scheduling -----------------------------------------------

    def test_view_carries_the_scheduled_start(self) -> None:
        future = time.time() + 7200
        self.controller.add("https://example.com/late.bin", start_at=future)
        self._pump()
        (download_id,) = list(self.controller._links)
        self.assertEqual(self.controller._links[download_id].not_before, future)
        (view,) = self.controller.list()
        self.assertEqual(view.not_before, future)

    def test_future_item_is_held_while_a_due_item_behind_it_starts(self) -> None:
        self._stub_start()
        self.controller._max_concurrent = 5
        self.controller.add("https://example.com/hold.bin", start_at=time.time() + 7200)
        self.controller.add("https://example.com/now.bin")
        self._pump()
        held, now_due = list(self.controller._pending)
        self.controller._schedule()
        # The due item behind the gate runs and leaves the queue (that is what starting
        # means for the scheduler); the scheduled item is neither started nor reordered.
        self.assertEqual(self.started, [now_due])
        self.assertEqual(list(self.controller._pending), [held])
        self.assertFalse(self.controller._links[held].running)

    def test_scheduled_item_starts_once_due(self) -> None:
        self._stub_start()
        self.controller.add("https://example.com/soon.bin", start_at=time.time() + 7200)
        self._pump()
        (download_id,) = list(self.controller._links)
        link = self.controller._links[download_id]
        self.controller._schedule()
        self.assertEqual(self.started, [])
        link.not_before = time.time() - 1  # the clock reached the scheduled start
        self.controller._schedule()
        self.assertEqual(self.started, [download_id])
        self.assertNotIn(download_id, self.controller._pending)

    def test_start_now_clears_the_gate_on_link_and_view(self) -> None:
        self.controller.add("https://example.com/gated.bin", start_at=time.time() + 7200)
        self._pump()
        (download_id,) = list(self.controller._links)
        self.controller._handle(("start_now", download_id))
        self.assertEqual(self.controller._links[download_id].not_before, 0.0)
        # The row snapshot refreshed too, otherwise "Queued (starts ...)" would linger.
        (view,) = self.controller.list()
        self.assertEqual(view.not_before, 0.0)
        self.assertEqual(self.controller._pending[0], download_id)

    def test_a_bad_start_at_is_treated_as_now(self) -> None:
        self._stub_start()
        self.controller._max_concurrent = 5
        self.controller.add("https://example.com/past.bin", start_at=time.time() - 10)
        self._pump()
        (download_id,) = list(self.controller._links)
        # A past gate must never hold the download: the schedule pass starts it at once.
        # (The stored value is the past epoch, released by the "not_before > now" check;
        # the contract this pins is behaviour, not the stored number.)
        self.controller._schedule()
        self.assertIn(download_id, self.started)
        # A junk value from a hand-built command must never wedge the scheduler.
        self.controller._handle(("add", {
            "url": "https://example.com/junk.bin", "folder": self._tmp.name,
            "filename": None, "conns": None, "referer": None, "start_at": "tomorrow"}))
        (junk_id,) = [i for i in self.controller._links
                      if self.controller._links[i].record.url.endswith("junk.bin")]
        self.assertEqual(self.controller._links[junk_id].not_before, 0.0)
        self.controller._schedule()
        self.assertIn(junk_id, self.started)

    # -- per-host request profiles ------------------------------------------

    def test_request_headers_merge_record_referer_and_host_profile(self) -> None:
        from dataclasses import replace
        from types import SimpleNamespace

        profiles = {
            "example.com": {"referer": "https://site", "user_agent": "UA",
                            "cookies": "sid=1"},
        }
        self.controller._settings = replace(self.settings, host_profiles=profiles)
        link = SimpleNamespace(record=SimpleNamespace(
            url="https://cdn.example.com/f.bin", referer=""))
        headers = self.controller._request_headers(link)
        self.assertEqual(headers, {"Referer": "https://site", "User-Agent": "UA",
                                   "Cookie": "sid=1"})
        # The record's own referer wins over the profile's.
        link = SimpleNamespace(record=SimpleNamespace(
            url="https://example.com/f.bin", referer="https://page"))
        headers = self.controller._request_headers(link)
        self.assertEqual(headers["Referer"], "https://page")
        # No record referer and no profile: nothing to send.
        self.controller._settings = replace(self.settings, host_profiles={})
        link = SimpleNamespace(record=SimpleNamespace(
            url="https://bare.org/f.bin", referer="https://page"))
        self.assertEqual(self.controller._request_headers(link), {"Referer": "https://page"})
        self.assertIsNone(self.controller._request_headers(
            SimpleNamespace(record=SimpleNamespace(url="https://bare.org/f.bin",
                                                   referer=""))))

    # -- segment progress pass-through ---------------------------------------

    def test_publish_progress_forwards_segment_counts(self) -> None:
        from types import SimpleNamespace

        engine_progress = SimpleNamespace(downloaded=10, total=100, speed=5.0,
                                          active_workers=2, elapsed=1.0,
                                          segments_done=12, segments_total=48)
        self.controller._publish_progress("dl-1", engine_progress)
        events = self.controller.bus.poll()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].segments_done, 12)
        self.assertEqual(events[0].segments_total, 48)
        # A plain segmented download (no segment attributes) publishes None counts.
        plain = SimpleNamespace(downloaded=1, total=2, speed=0.0, active_workers=1,
                                elapsed=0.0)
        self.controller._publish_progress("dl-2", plain)
        (event,) = self.controller.bus.poll()
        self.assertIsNone(event.segments_done)
        self.assertIsNone(event.segments_total)

    # -- auto-organise at add time -------------------------------------------

    def test_organise_sorts_new_downloads_into_category_folder(self) -> None:
        from dataclasses import replace

        self.controller._settings = replace(self.settings, auto_organise=True)
        self.controller.add("https://example.com/movie.mp4")
        self.controller.add("https://example.com/song.mp3")
        self._pump()
        by_url = {link.record.url: link for link in self.controller._links.values()}
        video = by_url["https://example.com/movie.mp4"]
        audio = by_url["https://example.com/song.mp3"]
        self.assertTrue(os.path.basename(video.folder) == "Video", video.folder)
        self.assertTrue(os.path.basename(audio.folder) == "Audio", audio.folder)
        self.assertIn(os.path.join("Video", "movie.mp4"),
                      video.record.final_path.replace("\\", os.sep))
        self.assertTrue(os.path.isdir(video.folder))

    def test_organise_off_leaves_the_folder_alone(self) -> None:
        self.controller.add("https://example.com/movie.mp4")
        self._pump()
        (link,) = self.controller._links.values()
        self.assertEqual(os.path.normpath(link.folder),
                         os.path.normpath(self._tmp.name))
        self.assertNotIn("Video", link.record.final_path)


class ControllerChecksumTests(unittest.TestCase):
    """Expected checksum verification and the persisted scheduled start.

    Same synchronous-pump fixture as :class:`ControllerQueueCommandTests`: the database and
    repository are installed by hand and commands are pumped through ``_handle``, so the
    assertions are about state, events and persisted rows, not timing.  The finished-file
    hash runs on real bytes written to a temp path (tiny files only).
    """

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-sum-")
        self.addCleanup(self._tmp.cleanup)
        self.settings = Settings(default_folder=self._tmp.name).normalized()
        self.db_path = os.path.join(self._tmp.name, "state.db")
        self.controller = DownloadController(EventBus(), settings=self.settings,
                                             db_path=self.db_path)
        self.controller._db = Database(self.db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)

    def _pump(self) -> None:
        while True:
            try:
                item = self.controller._commands.get_nowait()
            except queue.Empty:
                return
            self.controller._handle(item)

    def _pump_on(self, controller) -> None:
        while True:
            try:
                item = controller._commands.get_nowait()
            except queue.Empty:
                return
            controller._handle(item)

    def _fresh_controller(self):
        """A second controller over the same database, with no links loaded by default."""
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        controller = DownloadController(EventBus(), settings=self.settings, db_path=self.db_path)
        controller._db = Database(self.db_path)
        self.addCleanup(controller._db.close)
        controller._repo = DownloadRepository(controller._db)
        return controller

    def _result(self, path: str, size: int, sha256: str):
        from amdownloader.engine.download import DownloadResult

        return DownloadResult(path=path, size=size, sha256=sha256, fetched_bytes=size,
                              elapsed=0.1, complete=True)

    # -- matching checksum -------------------------------------------------

    def test_matching_checksum_completes_and_logs_verification(self) -> None:
        from amdownloader.app.events import Finished, LogLine, StateChanged
        from amdownloader.util.hashutil import sha256_file

        path = os.path.join(self._tmp.name, "good.bin")
        with open(path, "wb") as handle:
            handle.write(b"checksum-verified-bytes")
        digest = sha256_file(path)
        self.controller.add("https://example.com/good.bin", expected_sha256=digest)
        self._pump()
        (download_id,) = list(self.controller._links)
        self.controller.bus.poll()  # drain the queued StateChanged; we only inspect the finish pass
        self.controller._handle(("finished", download_id, self._result(path, 23, digest)))
        events = self.controller.bus.poll()
        kinds = [type(event).__name__ for event in events]
        self.assertEqual(kinds, ["Finished", "LogLine", "StateChanged"])
        self.assertIsInstance(events[0], Finished)
        self.assertIsInstance(events[1], LogLine)
        self.assertIn("checksum verified", events[1].message)
        self.assertIsInstance(events[2], StateChanged)
        self.assertEqual(events[2].state, "complete")
        self.assertEqual(self.controller._links[download_id].state, "complete")
        self.assertEqual(self.controller._repo.get_download(download_id).state, "complete")
        self.assertTrue(os.path.isfile(path))  # file kept on disk

    # -- mismatching checksum ----------------------------------------------

    def test_mismatching_checksum_fails_without_a_finished_event(self) -> None:
        import hashlib
        from amdownloader.app.events import Failed

        path = os.path.join(self._tmp.name, "bad.bin")
        with open(path, "wb") as handle:
            handle.write(b"actual content on disk")
        expected = hashlib.sha256(b"some other content entirely").hexdigest()
        self.controller.add("https://example.com/bad.bin", expected_sha256=expected)
        self._pump()
        (download_id,) = list(self.controller._links)
        self.controller.bus.poll()
        self.controller._handle(("finished", download_id, self._result(path, 22, expected)))
        events = self.controller.bus.poll()
        kinds = [type(event).__name__ for event in events]
        self.assertNotIn("Finished", kinds, "a checksum mismatch must never publish Finished")
        self.assertIn("Failed", kinds)
        failed = next(event for event in events if isinstance(event, Failed))
        self.assertIn("checksum did not match", failed.message)
        link = self.controller._links[download_id]
        self.assertEqual(link.state, "failed")
        self.assertIn("checksum did not match", link.record.error)
        self.assertIn("checksum did not match",
                      self.controller._repo.get_download(download_id).error)
        self.assertTrue(os.path.isfile(path))  # the file is left for the user to decide on

    # -- unreadable finished file (OSError path) ---------------------------

    def test_unreadable_finished_file_fails_not_raises(self) -> None:
        from amdownloader.app.events import Failed

        missing = os.path.join(self._tmp.name, "gone.bin")  # never created
        self.controller.add("https://example.com/gone.bin", expected_sha256="ab" * 32)
        self._pump()
        (download_id,) = list(self.controller._links)
        self.controller.bus.poll()
        # Must not raise even though sha256_file hits FileNotFoundError (an OSError).
        self.controller._handle(("finished", download_id, self._result(missing, 8, "ab" * 32)))
        events = self.controller.bus.poll()
        kinds = [type(event).__name__ for event in events]
        self.assertNotIn("Finished", kinds)
        failed = next(event for event in events if isinstance(event, Failed))
        self.assertIn("could not read the finished file", failed.message)
        self.assertEqual(self.controller._links[download_id].state, "failed")
        self.assertIn("could not read the finished file",
                      self.controller._repo.get_download(download_id).error)

    # -- junk digest dropped on add, never blocks the download -------------

    def test_junk_digest_is_ignored_and_download_still_queues(self) -> None:
        from amdownloader.app.events import LogLine

        self.controller.add("https://example.com/junk.bin", expected_sha256="not-a-digest")
        self._pump()
        (download_id,) = list(self.controller._links)  # the download was still queued
        stored = self.controller._repo.get_download(download_id)
        self.assertIsNone(stored.expected_sha256)
        # add() normalises on the caller thread and logs the drop; nothing is verified later.
        self.assertEqual(self.controller._links[download_id].record.expected_sha256, None)
        events = self.controller.bus.poll()
        notes = [event for event in events
                 if isinstance(event, LogLine) and "ignoring unusable expected checksum"
                 in event.message]
        self.assertTrue(notes, "the ignored checksum must be reported as a log line")

    # -- sha256sum-style line normalised -----------------------------------

    def test_sha256sum_line_stores_bare_lowercase_digest(self) -> None:
        hex64 = "AB" * 32  # 64 hex characters, deliberately upper-case
        line = f"{hex64}  file.bin"
        self.controller.add("https://example.com/sum.bin", expected_sha256=line)
        self._pump()
        (download_id,) = list(self.controller._links)
        stored = self.controller._repo.get_download(download_id).expected_sha256
        self.assertEqual(stored, hex64.lower())
        self.assertEqual(len(stored), 64)
        self.assertNotIn(" ", stored)

    # -- scheduled start persists across a restart -------------------------

    def test_scheduled_start_survives_restart_and_readd_clears_it(self) -> None:
        from amdownloader.app.controller import _epoch_from_iso, _iso_from_epoch

        future = time.time() + 7200
        self.controller.add("https://example.com/later.bin", start_at=future)
        self._pump()
        (download_id,) = list(self.controller._links)
        stored = self.controller._repo.get_download(download_id)
        self.assertIsInstance(stored.not_before, str)
        self.assertAlmostEqual(_epoch_from_iso(stored.not_before), future, delta=2)

        # A second controller over the same database restores the gate as a future epoch.
        restart = self._fresh_controller()
        restart._load_existing(restart._repo)
        restored = restart._links[download_id].not_before
        self.assertGreater(restored, time.time())
        self.assertAlmostEqual(restored, future, delta=2)

        # Re-adding the same resumable row (part file present) with no start time clears it.
        part = self.controller._links[download_id].record.part_path
        with open(part, "wb"):
            pass
        readder = self._fresh_controller()  # no _load_existing, so the link is not tracked as dup
        readder._handle(("add", {
            "url": "https://example.com/later.bin", "folder": self._tmp.name,
            "filename": None, "conns": None, "referer": None, "start_at": None,
            "expected_sha256": None}))
        self.assertIsNone(readder._repo.get_download(download_id).not_before)
        # And an absent start_at stores no gate at all.
        self.assertIsNone(_iso_from_epoch(None))

    # -- regression: full-row upsert in _cmd_prepared keeps both fields ----

    def test_prepared_upsert_preserves_checksum_and_schedule(self) -> None:
        from amdownloader.engine.planner import DownloadPlan
        from amdownloader.util.hashutil import sha256_file

        path = os.path.join(self._tmp.name, "prep.bin")
        with open(path, "wb") as handle:
            handle.write(b"prepared bytes")
        digest = sha256_file(path)
        future = time.time() + 3600
        self.controller.add("https://example.com/prep.bin", expected_sha256=digest,
                            start_at=future)
        self._pump()
        (download_id,) = list(self.controller._links)
        link = self.controller._links[download_id]
        before = self.controller._repo.get_download(download_id)
        plan = DownloadPlan(size=len(b"prepared bytes"), ranges_ok=True, etag=None,
                            last_modified=None, filename="prep.bin",
                            final_url="https://example.com/prep.bin")
        self.controller._handle(("prepared", download_id, plan, link.record.final_path))
        after = self.controller._repo.get_download(download_id)
        # The full-row upsert writes from the in-memory record; both new columns must survive.
        self.assertEqual(after.expected_sha256, before.expected_sha256)
        self.assertEqual(after.expected_sha256, digest)
        self.assertEqual(after.not_before, before.not_before)
        self.assertIsInstance(after.not_before, str)
        from amdownloader.app.controller import _epoch_from_iso
        self.assertAlmostEqual(_epoch_from_iso(after.not_before), future, delta=2)
        self.assertEqual(after.state, "active")


class ControllerRemoveFilesTests(unittest.TestCase):
    """The remove command: untracking, optional file deletion, and failure isolation.

    Same synchronous-pump fixture as :class:`ControllerQueueCommandTests`.  Every path
    the deletion may touch lives under a private temp dir; the controller derives them
    from the record alone (never from UI text), which is why these tests build files on
    the record's own final/part/spool/checkpoint slots.  ``_DELETE_ATTEMPTS`` and
    ``_DELETE_RETRY_DELAY`` are read at call time, so the failure tests patch them and
    never sleep a real second.
    """

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-rm-")
        self.addCleanup(self._tmp.cleanup)
        settings = Settings(default_folder=self._tmp.name).normalized()
        db_path = os.path.join(self._tmp.name, "state.db")
        self.controller = DownloadController(EventBus(), settings=settings, db_path=db_path)
        self.controller._db = Database(db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)

    def _pump(self) -> None:
        while True:
            try:
                item = self.controller._commands.get_nowait()
            except queue.Empty:
                return
            self.controller._handle(item)

    def _added(self, url: str) -> str:
        self.controller.add(url)
        self._pump()
        (download_id,) = list(self.controller._links)
        return download_id

    def _materialise(self, download_id: str) -> tuple[str, str, str, str]:
        """Create final, part, spool directory (one file inside) and checkpoint."""
        from amdownloader.engine.playlist import stream_paths

        record = self.controller._repo.get_download(download_id)
        final = str(record.final_path)
        part = str(record.part_path)
        spool, checkpoint = stream_paths(part)
        spool, checkpoint = str(spool), str(checkpoint)
        with open(final, "wb") as handle:
            handle.write(b"final bytes")
        with open(part, "wb") as handle:
            handle.write(b"part bytes")
        os.makedirs(spool)
        with open(os.path.join(spool, "part-000001.bin"), "wb") as handle:
            handle.write(b"chunk")
        with open(checkpoint, "wb") as handle:
            handle.write(b"{}")
        return final, part, spool, checkpoint

    def _events(self):
        return self.controller.bus.poll()

    # -- (a) default: untrack only, (h) public call without the second argument --

    def test_remove_without_flag_keeps_every_file_and_drops_the_row(self) -> None:
        from amdownloader.app.events import LogLine, StateChanged

        download_id = self._added("https://example.com/keep.bin")
        paths = self._materialise(download_id)
        self._events()  # drain the queued StateChanged
        self.controller.remove(download_id)  # public API, no second argument
        self._pump()
        for path in paths:
            self.assertTrue(os.path.lexists(path), f"{path} must survive a plain untrack")
        self.assertTrue(os.path.isdir(spool_dir := paths[2]), f"{spool_dir} must survive")
        self.assertIsNone(self.controller._repo.get_download(download_id))
        self.assertNotIn(download_id, self.controller._links)
        self.assertNotIn(download_id, self.controller._views)
        events = self._events()
        self.assertEqual([event for event in events if isinstance(event, LogLine)], [],
                         "a plain untrack must not publish a deletion summary")
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])

    # -- (b) delete_files=True removes all four owned artifacts ---------------

    def test_remove_with_delete_files_removes_final_part_spool_and_checkpoint(self) -> None:
        from amdownloader.app.events import LogLine, StateChanged

        download_id = self._added("https://example.com/gone.bin")
        final, part, spool, checkpoint = self._materialise(download_id)
        self._events()
        self.controller.remove(download_id, True)
        self._pump()
        for path in (final, part, checkpoint):
            self.assertFalse(os.path.lexists(path), f"{path} must be deleted")
        self.assertFalse(os.path.isdir(spool), "the stream spool directory must be removed")
        self.assertIsNone(self.controller._repo.get_download(download_id))
        events = self._events()
        logs = [event for event in events if isinstance(event, LogLine)]
        self.assertEqual(len(logs), 1, "exactly one summary line per removal")
        self.assertIn("deleted 4 item(s)", logs[0].message)
        self.assertNotIn("failed", logs[0].message)
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])

    # -- (c) missing paths are nothing to do, not a failure -------------------

    def test_remove_with_delete_files_is_quiet_when_nothing_exists(self) -> None:
        from amdownloader.app.events import LogLine, StateChanged

        download_id = self._added("https://example.com/never.bin")  # no file was created
        self._events()
        self.controller.remove(download_id, True)  # must not raise
        self._pump()
        self.assertIsNone(self.controller._repo.get_download(download_id))
        events = self._events()
        logs = [event for event in events if isinstance(event, LogLine)]
        self.assertEqual(len(logs), 1)
        self.assertIn("deleted 0 item(s)", logs[0].message)
        self.assertNotIn("failed", logs[0].message)
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])

    # -- (d) a directory at a file slot is refused, never deleted -------------

    def test_directory_at_the_final_slot_is_refused_and_the_row_still_goes(self) -> None:
        from amdownloader.app.events import LogLine, StateChanged

        download_id = self._added("https://example.com/dir.bin")
        record = self.controller._repo.get_download(download_id)
        final = str(record.final_path)
        os.makedirs(final)
        self._events()
        self.controller.remove(download_id, True)
        self._pump()
        self.assertTrue(os.path.isdir(final),
                        "a directory at a file slot must never be deleted")
        self.assertIsNone(self.controller._repo.get_download(download_id))
        events = self._events()
        logs = [event for event in events if isinstance(event, LogLine)]
        self.assertEqual(len(logs), 1)
        self.assertIn("deleted 0 item(s)", logs[0].message)
        self.assertIn("1 failed", logs[0].message)
        self.assertIn("refusing to delete an unexpected directory", logs[0].message)
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])

    # -- (e) a locked file: row removed, failure reported, no escape ----------

    def test_deletion_failure_removes_the_row_and_names_the_failure(self) -> None:
        import amdownloader.app.controller as controller_mod
        from amdownloader.app.events import LogLine, StateChanged
        from unittest.mock import patch

        download_id = self._added("https://example.com/locked.bin")
        final, part, spool, checkpoint = self._materialise(download_id)
        real_unlink = os.unlink

        def locked(path, *args, **kwargs):
            # Match by full path so spool-internal calls (any call style) still work.
            if os.path.normcase(os.path.abspath(os.fspath(path))) == \
                    os.path.normcase(os.path.abspath(final)):
                raise PermissionError(13, "another process is using the file")
            return real_unlink(path, *args, **kwargs)

        self._events()
        with patch.object(controller_mod, "_DELETE_ATTEMPTS", 2), \
                patch.object(controller_mod, "_DELETE_RETRY_DELAY", 0.0), \
                patch.object(os, "unlink", side_effect=locked):
            self.controller.remove(download_id, True)
            self._pump()
        events = self._events()
        logs = [event for event in events if isinstance(event, LogLine)]
        self.assertEqual(len(logs), 1)
        self.assertFalse(logs[0].message.startswith("controller:"),
                         f"an exception escaped the handler: {logs[0].message}")
        self.assertIn("deleted 3 item(s)", logs[0].message)
        self.assertIn("1 failed", logs[0].message)
        self.assertIn("PermissionError", logs[0].message)
        self.assertTrue(os.path.lexists(final), "the locked file stays on disk")
        self.assertFalse(os.path.lexists(part))
        self.assertFalse(os.path.lexists(checkpoint))
        self.assertFalse(os.path.isdir(spool))
        self.assertIsNone(self.controller._repo.get_download(download_id))
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])

    # -- (f) a running download is stopped before its row dies ----------------

    def test_remove_of_a_running_download_stops_it_and_drops_the_row(self) -> None:
        from amdownloader.app.events import StateChanged
        from unittest.mock import Mock

        download_id = self._added("https://example.com/live.bin")
        link = self.controller._links[download_id]
        link.running = True
        engine = Mock()
        link.engine = engine
        self._events()
        self.controller.remove(download_id, True)
        self._pump()
        self.assertTrue(link.stop.is_set(),
                        "removing a running download must set its stop event")
        engine.request_stop.assert_called_once_with()
        self.assertNotIn(download_id, self.controller._links)
        self.assertIsNone(self.controller._repo.get_download(download_id))
        events = self._events()
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])

    # -- (g) back-compatibility: the old two-tuple command ---------------------

    def test_legacy_two_tuple_remove_command_removes_the_row(self) -> None:
        from amdownloader.app.events import LogLine, StateChanged

        download_id = self._added("https://example.com/legacy.bin")
        self._events()
        # Pre-delete_files command format, as an older queue replay would carry it.
        # An IndexError here would surface as a "controller: ..." LogLine.
        self.controller._handle(("remove", download_id))
        self.assertIsNone(self.controller._repo.get_download(download_id))
        events = self._events()
        self.assertEqual([event for event in events if isinstance(event, LogLine)], [],
                         "the legacy format must behave as delete_files=False")
        states = [event.state for event in events if isinstance(event, StateChanged)]
        self.assertEqual(states, ["removed"])


class RunnerHarnessMixin:
    """Shared plumbing for tests that drive ``_runner_main`` directly.

    ``_runner_main`` is the runner thread's body: probe -> destination choice -> engine
    construction -> ``engine.run()``.  These tests install a fake ``probe`` and a fake
    ``DownloadEngine`` in the controller module, so the assertions are about what the
    controller *decided* (which destination, which keyword arguments, which reservation is
    held) with no sockets and no SQLite writes from the runner.
    """

    def _plan(self, name: str = "same.bin", size: int = 1024):
        from amdownloader.engine.planner import DownloadPlan

        return DownloadPlan(size=size, ranges_ok=True, etag='"v1"', last_modified=None,
                            filename=name, final_url=f"https://example.com/{name}")

    def _link(self, download_id: str, name: str = "same.bin"):
        from amdownloader.app.controller import _Link
        from amdownloader.store.repository import DownloadRecord

        record = DownloadRecord(
            id=download_id, url=f"https://example.com/{name}", final_path="", part_path="",
            size=1024, etag=None, last_modified=None, content_type=None, state="queued",
            conns=2)
        return _Link(id=download_id, record=record, folder=self.folder, filename=None,
                     conns=2, stop=threading.Event())

    def _fake_engine(self, configs: list, engine_kwargs: list, *,
                     ready: threading.Event | None = None,
                     barrier: threading.Barrier | None = None,
                     hold: threading.Event | None = None,
                     raises: BaseException | None = None):
        class FakeEngine:
            def __init__(self, config, *args, **kwargs):
                configs.append(config)
                engine_kwargs.append(kwargs)
                if ready is not None:
                    ready.set()

            def run(self):
                if raises is not None:
                    raise raises
                if barrier is not None:
                    barrier.wait(5)
                if hold is not None:
                    hold.wait(5)
                return type("Result", (), {"complete": True, "path": "", "size": 0,
                                           "sha256": "", "fetched_bytes": 0,
                                           "restarts": 0, "error": None})()

        return FakeEngine

    def _install_fakes(self, engine_cls, plan) -> None:
        """Patch the runner's ``probe``/``DownloadEngine`` for the whole test.

        Started, not scoped: a runner thread looks those names up on its own schedule, so
        a ``with`` block that ends when the threads are merely *started* would let a slow
        runner reach the real network probe.  ``addCleanup`` stops them after the test has
        joined every thread.
        """
        from unittest.mock import patch

        probe_patch = patch("amdownloader.app.controller.probe", return_value=plan)
        engine_patch = patch("amdownloader.app.controller.DownloadEngine", engine_cls)
        probe_patch.start()
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.addCleanup(probe_patch.stop)

    def _start_runners(self, links) -> list[threading.Thread]:
        threads = [threading.Thread(target=self.controller._runner_main, args=(link,),
                                    name=f"runner-{link.id}", daemon=True)
                   for link in links]
        for thread in threads:
            thread.start()
        return threads

    def _queued(self, kind: str) -> list[tuple[Any, ...]]:
        items: list[tuple[Any, ...]] = []
        while True:
            try:
                item = self.controller._commands.get_nowait()
            except queue.Empty:
                return [i for i in items if i[0] == kind]
            items.append(item)


class ControllerDestinationReservationTests(RunnerHarnessMixin, unittest.TestCase):
    """V1: two live downloads of the same name must never share a destination or part file.

    Before the fix both runners resolved ``same.bin`` (the final file does not exist yet,
    only its ``.amdl-part``, and neither runner looked at the other's reservation), so both
    the ``EngineConfig.dest`` and the ``EngineConfig.part_path`` collided and the second
    ``os.replace`` committed over the first one's bytes.
    """

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-dest-")
        self.addCleanup(self._tmp.cleanup)
        self.folder = self._tmp.name
        settings = Settings(default_folder=self.folder).normalized()
        db_path = os.path.join(self.folder, "state.db")
        self.controller = DownloadController(EventBus(), settings=settings, db_path=db_path)
        self.controller._db = Database(db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)

    # -- (a) two live runners, same name --------------------------------------

    def test_two_concurrent_same_name_downloads_get_different_destinations(self) -> None:
        configs: list[object] = []
        kwargs: list[dict] = []
        both_live = threading.Event()
        hold = threading.Event()
        barrier = threading.Barrier(2, action=both_live.set)
        engine_cls = self._fake_engine(configs, kwargs, barrier=barrier, hold=hold)
        links = [self._link("dl-1"), self._link("dl-2")]
        self._install_fakes(engine_cls, self._plan())
        try:
            threads = self._start_runners(links)
            self.assertTrue(both_live.wait(5), "both runners must be live at once")
            self.assertEqual(len(configs), 2, "the engine was not built twice")
            names = sorted(os.path.basename(os.fspath(config.dest)) for config in configs)
            self.assertEqual(names, ["same (1).bin", "same.bin"],
                             "two live downloads must not resolve the same destination")
            parts = [os.fspath(config.part_path) for config in configs]
            self.assertEqual(len(set(parts)), 2, f"the part paths collide: {parts}")
            for config in configs:
                self.assertEqual(os.fspath(config.part_path),
                                 os.fspath(config.dest) + ".amdl-part",
                                 "the part file must belong to the reserved destination")
            self.assertEqual(len(self.controller._reserved_dests), 2,
                             "each live runner must hold exactly one reservation")
        finally:
            hold.set()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive(), "a held runner must finish once released")
        self.assertEqual(self.controller._reserved_dests, set(),
                         "every reservation must be released when the runner exits")

    # -- (b) the next free name while both are live, and no leak afterwards ----

    def test_third_reservation_while_both_live_takes_the_next_free_name(self) -> None:
        configs: list[object] = []
        kwargs: list[dict] = []
        both_live = threading.Event()
        hold = threading.Event()
        barrier = threading.Barrier(2, action=both_live.set)
        engine_cls = self._fake_engine(configs, kwargs, barrier=barrier, hold=hold)
        links = [self._link("dl-1"), self._link("dl-2")]
        self._install_fakes(engine_cls, self._plan())
        try:
            threads = self._start_runners(links)
            self.assertTrue(both_live.wait(5))
            third = self.controller._reserve_destination(self.folder, "same.bin")
            self.assertEqual(os.path.basename(os.fspath(third)), "same (2).bin",
                             "the next claim must skip both live reservations")
            self.assertEqual(len(self.controller._reserved_dests), 3)
            self.controller._release_destination(third)
            self.assertEqual(len(self.controller._reserved_dests), 2)
            self.controller._release_destination(third)  # idempotent
            self.assertEqual(len(self.controller._reserved_dests), 2)
        finally:
            hold.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(self.controller._reserved_dests, set(), "no reservation may leak")
        again = self.controller._reserve_destination(self.folder, "same.bin")
        self.assertEqual(os.path.basename(os.fspath(again)), "same.bin",
                         "a freed name must be claimable from the start again")
        self.controller._release_destination(again)

    # -- (c) release on every early exit ---------------------------------------

    def test_an_engine_failure_releases_the_reservation(self) -> None:
        configs: list[object] = []
        engine_cls = self._fake_engine(configs, [], raises=RuntimeError("boom"))
        link = self._link("dl-1")
        from unittest.mock import patch

        with patch("amdownloader.app.controller.probe", return_value=self._plan()), \
                patch("amdownloader.app.controller.DownloadEngine", engine_cls):
            self.controller._runner_main(link)
        self.assertEqual(self._queued("failed"), [("failed", "dl-1", "RuntimeError: boom")])
        self.assertEqual(self.controller._reserved_dests, set(),
                         "a failed runner must free the name it claimed")
        self.controller._release_destination(configs[0].dest)  # idempotent, still empty
        self.assertEqual(self.controller._reserved_dests, set())
        again = self.controller._reserve_destination(self.folder, "same.bin")
        self.assertEqual(os.path.basename(os.fspath(again)), "same.bin",
                         "a failed runner must hand the plain name back to the next download")
        self.controller._release_destination(again)
        self.assertEqual(self.controller._reserved_dests, set())

    def test_a_probe_failure_releases_nothing_and_claims_nothing(self) -> None:
        from unittest.mock import patch

        from amdownloader.engine.errors import TransientError

        link = self._link("dl-1")
        with patch("amdownloader.app.controller.probe",
                   side_effect=TransientError("no route")):
            self.controller._runner_main(link)
        self.assertEqual(self._queued("failed"), [("failed", "dl-1", "TransientError: no route")])
        self.assertEqual(self.controller._reserved_dests, set())

    def test_a_stopped_runner_releases_the_reservation(self) -> None:
        configs: list[object] = []
        engine_cls = self._fake_engine(configs, [])
        link = self._link("dl-1")
        link.stop.set()
        from unittest.mock import patch

        with patch("amdownloader.app.controller.probe", return_value=self._plan()), \
                patch("amdownloader.app.controller.DownloadEngine", engine_cls):
            self.controller._runner_main(link)
        self.assertEqual([item[0] for item in self._all_queued()], ["stopped"])
        self.assertEqual(configs, [], "a stopped runner must not build an engine")
        self.assertEqual(self.controller._reserved_dests, set(),
                         "the stop path must free the name it claimed before checking stop")
        again = self.controller._reserve_destination(self.folder, "same.bin")
        self.assertEqual(os.path.basename(os.fspath(again)), "same.bin",
                         "a stopped runner must hand the plain name back to the next download")
        self.controller._release_destination(again)
        self.assertEqual(self.controller._reserved_dests, set())

    def _all_queued(self) -> list[tuple[Any, ...]]:
        items: list[tuple[Any, ...]] = []
        while True:
            try:
                items.append(self.controller._commands.get_nowait())
            except queue.Empty:
                return items

    # -- (d) a resumed download owns its recorded path -------------------------

    def test_a_resume_registers_the_recorded_destination_without_renaming(self) -> None:
        from pathlib import Path

        from amdownloader.util.paths import part_path

        recorded = os.path.join(self.folder, "same.bin")
        part = os.fspath(part_path(recorded))
        with open(part, "wb") as handle:
            handle.write(b"\0" * 1024)  # matches the plan size, so the resume is real

        configs: list[object] = []
        ready = threading.Event()
        hold = threading.Event()
        engine_cls = self._fake_engine(configs, [], ready=ready, hold=hold)
        link = self._link("dl-1")
        link.resume = True
        link.record.final_path = recorded
        link.record.part_path = part

        from unittest.mock import patch

        with patch("amdownloader.app.controller.probe", return_value=self._plan()), \
                patch("amdownloader.app.controller.DownloadEngine", engine_cls):
            thread = threading.Thread(target=self.controller._runner_main, args=(link,),
                                      daemon=True)
            thread.start()
            try:
                self.assertTrue(ready.wait(5), "the resumed engine was never built")
                self.assertEqual(os.fspath(configs[0].dest), recorded,
                                 "a resumed download must keep the path it already owns")
                self.assertIn(self.controller._dest_key(recorded),
                              self.controller._reserved_dests,
                              "a resumed download must still book its destination")
                fresh = self.controller._reserve_destination(self.folder, "same.bin")
                self.assertEqual(os.path.basename(os.fspath(fresh)), "same (1).bin",
                                 "a new download must route around the resumed path")
                self.controller._release_destination(fresh)
            finally:
                hold.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.controller._reserved_dests, set())
        self.assertEqual(Path(part).stat().st_size, 1024,
                         "the reservation must not touch the resumed part file")

    def test_a_stale_resume_falls_back_to_a_reserved_name(self) -> None:
        from amdownloader.util.paths import part_path

        recorded = os.path.join(self.folder, "same.bin")
        part = os.fspath(part_path(recorded))
        with open(part, "wb") as handle:
            handle.write(b"\0" * 10)  # wrong size: the resume is rejected

        configs: list[object] = []
        engine_cls = self._fake_engine(configs, [])
        link = self._link("dl-1")
        link.resume = True
        link.record.final_path = recorded
        link.record.part_path = part

        from unittest.mock import patch

        with patch("amdownloader.app.controller.probe", return_value=self._plan()), \
                patch("amdownloader.app.controller.DownloadEngine", engine_cls):
            self.controller._runner_main(link)
        # The recorded path can arrive in 8.3 form (``ARFANM~1``); the controller resolves
        # to the long form, so compare canonical identities, not raw spellings.
        self.assertEqual(self.controller._dest_key(configs[0].dest),
                         self.controller._dest_key(recorded))
        self.assertEqual(os.path.basename(os.fspath(configs[0].dest)), "same.bin",
                         "a rejected resume must fall back to this folder's normal name, "
                         "not a renamed duplicate")
        self.assertEqual(self.controller._reserved_dests, set())


class ControllerProbeProxyTests(RunnerHarnessMixin, unittest.TestCase):
    """V4: the very first network request must use the configured proxy.

    The runner probed the URL with no ``proxy`` argument at all, so ``HttpConnection``
    resolved one from the *environment* while every later engine request used the proxy the
    user had configured.  A download could therefore be probed over a route the owner never
    chose (or blocked the probe entirely), and the probe's answer decided the whole plan.
    """

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-proxy-")
        self.addCleanup(self._tmp.cleanup)
        self.folder = self._tmp.name
        self.settings = Settings(default_folder=self.folder).normalized()
        db_path = os.path.join(self.folder, "state.db")
        self.controller = DownloadController(EventBus(), settings=self.settings,
                                             db_path=db_path)
        self.controller._db = Database(db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)

    def _probe_kwargs(self, *, proxy: str, proxy_password: str) -> dict[str, Any]:
        from dataclasses import replace
        from unittest.mock import patch

        self.controller._settings = replace(self.settings, proxy=proxy,
                                            proxy_password=proxy_password)
        seen: dict[str, Any] = {}

        def fake_probe(url: str, **kwargs: Any):
            seen["url"] = url
            seen.update(kwargs)
            return self._plan()

        configs: list[object] = []
        engine_cls = self._fake_engine(configs, [])
        link = self._link("dl-1")
        with patch("amdownloader.app.controller.probe", side_effect=fake_probe), \
                patch("amdownloader.app.controller.DownloadEngine", engine_cls):
            self.controller._runner_main(link)
        self.assertIn("url", seen, "the runner never probed the URL")
        self.assertEqual(os.fspath(configs[0].proxy), proxy,
                         "the engine must keep getting the same proxy as the probe")
        return seen

    def test_the_probe_gets_the_configured_socks5_proxy(self) -> None:
        seen = self._probe_kwargs(proxy="socks5://127.0.0.1:1080", proxy_password="pw")
        self.assertIn("proxy", seen, "the probe must be given the proxy keyword explicitly")
        self.assertEqual(seen["proxy"], "socks5://127.0.0.1:1080")
        self.assertEqual(seen["proxy_password"], "pw")

    def test_an_empty_proxy_is_passed_as_empty_not_omitted(self) -> None:
        """Omitting the keyword lets an environment proxy sneak into the first request."""
        seen = self._probe_kwargs(proxy="", proxy_password="")
        self.assertIn("proxy", seen)
        self.assertEqual(seen["proxy"], "")
        self.assertIn("proxy_password", seen)
        self.assertEqual(seen["proxy_password"], "")

    def test_a_password_only_proxy_spec_never_reaches_the_probe_kwargs_unpaired(self) -> None:
        seen = self._probe_kwargs(proxy="http://127.0.0.1:8888", proxy_password="hunter2")
        self.assertNotIn("hunter2", os.fspath(seen["url"]),
                         "the password must not be smuggled into the URL")
        self.assertEqual(seen["proxy_password"], "hunter2")


class ControllerResumeIdentityTests(RunnerHarnessMixin, unittest.TestCase):
    """V2 at the controller boundary: the expected identity is the whole validator."""

    def setUp(self) -> None:
        import tempfile
        from amdownloader.app.settings import Settings
        from amdownloader.store.db import Database
        from amdownloader.store.repository import DownloadRepository

        self._tmp = tempfile.TemporaryDirectory(prefix="amdl-validator-")
        self.addCleanup(self._tmp.cleanup)
        self.folder = self._tmp.name
        settings = Settings(default_folder=self.folder).normalized()
        db_path = os.path.join(self.folder, "state.db")
        self.controller = DownloadController(EventBus(), settings=settings, db_path=db_path)
        self.controller._db = Database(db_path)
        self.addCleanup(self.controller._db.close)
        self.controller._repo = DownloadRepository(self.controller._db)

    def _kwargs_for(self, *, etag: str | None, last_modified: str | None,
                    with_resume: bool) -> dict[str, Any]:
        from unittest.mock import patch

        from amdownloader.engine.segmenter import SegmentTask

        configs: list[object] = []
        kwargs: list[dict] = []
        engine_cls = self._fake_engine(configs, kwargs)
        link = self._link("dl-1")
        link.record.etag = etag
        link.record.last_modified = last_modified
        if with_resume:
            link.resume_tasks = [SegmentTask(idx=0, start=0, end=1023, pos=512)]
        with patch("amdownloader.app.controller.probe", return_value=self._plan()), \
                patch("amdownloader.app.controller.DownloadEngine", engine_cls):
            self.controller._runner_main(link)
        return kwargs[0]

    def test_a_last_modified_only_record_carries_its_validator_to_the_engine(self) -> None:
        """The V2 gap at the controller: an ETag-less record used to say "no identity"."""
        kwargs = self._kwargs_for(etag=None, last_modified='"lm-1"', with_resume=True)
        self.assertIn("expected_validator", kwargs,
                      "the controller must hand the engine the persisted validator")
        self.assertEqual(kwargs["expected_validator"], '"lm-1"')

    def test_the_etag_wins_when_both_validators_are_persisted(self) -> None:
        kwargs = self._kwargs_for(etag='"v1"', last_modified='"lm-1"', with_resume=True)
        self.assertEqual(kwargs["expected_validator"], '"v1"')

    def test_without_resume_tasks_the_expected_validator_is_none(self) -> None:
        kwargs = self._kwargs_for(etag='"v1"', last_modified='"lm-1"', with_resume=False)
        self.assertIsNone(kwargs["expected_validator"])

    def test_the_deprecated_expected_etag_keyword_is_gone_from_the_call_site(self) -> None:
        kwargs = self._kwargs_for(etag='"v1"', last_modified=None, with_resume=True)
        self.assertNotIn("expected_etag", kwargs,
                         "the call site must use the generalised keyword")


if __name__ == "__main__":
    unittest.main()
