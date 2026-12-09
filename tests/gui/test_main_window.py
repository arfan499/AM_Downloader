import socket
import threading
import time
import tkinter as tk
import unittest
import gc
import json
import queue
from dataclasses import replace
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
from tests.support import ServerTestCase
from amdownloader import __version__
from amdownloader.app import update as update_mod
from amdownloader.app.controller import DownloadController, DownloadView
from amdownloader.app.events import EventBus, Progress
from amdownloader.app.settings import Settings
from amdownloader.ui.main_window import MainWindow
from amdownloader.ui.main_window import _ApiAddCallback
from amdownloader.ui.main_window import (AUTO_PROGRESS_INTERVAL_S, AUTO_UPDATE_THREAD,
                                         _auto_update_worker, queue_is_busy)
from amdownloader.ui.settings_dialog import SettingsDialog
from amdownloader.ui.strings import TEXT
from amdownloader.util.paths import appdata_dir

def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dialog_text(widget):
    """First ttk label text under *widget* - the restart prompt's message line."""
    for child in widget.winfo_children():
        if isinstance(child, ttk.Label):
            text = str(child.cget("text"))
            if text:
                return text
        found = dialog_text(child)
        if found:
            return found
    return ""


def find_button(widget, label):
    """First ttk button under *widget* whose text is *label*.

    Used to answer the restart prompt by invoking its real button, instead of running a
    nested Tk ``wait_window`` loop inside an ``after`` callback.
    """
    for child in widget.winfo_children():
        if isinstance(child, ttk.Button) and str(child.cget("text")) == label:
            return child
        found = find_button(child, label)
        if found is not None:
            return found
    return None

class _FakeRows:
    """Deterministic controller snapshot with recorded per-id command calls."""

    def __init__(self, case, views, failures=None):
        self.views = list(views)
        self.calls = {"pause": [], "resume": [], "remove": []}
        self.list_calls = 0
        self._failures = failures or {}
        for kind in self.calls:
            patcher = patch.object(case.controller, kind, self._recorder(kind))
            patcher.start()
            case.addCleanup(patcher.stop)
        patcher = patch.object(case.controller, "list", self._lister)
        patcher.start()
        case.addCleanup(patcher.stop)

    def _lister(self):
        self.list_calls += 1
        return list(self.views)

    def _recorder(self, kind):
        def command(download_id):
            self.calls[kind].append(download_id)
            failure = self._failures.get(kind, {}).get(download_id)
            if failure is not None:
                raise failure
        return command

class MainWindowTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self._orig_check = update_mod.check
        update_mod.check = lambda timeout=10.0, **kwargs: None
        self.addCleanup(setattr, update_mod, "check", self._orig_check)
        # Profile guard. MainWindow.__init__ reports the outcome of the last update hand-off,
        # and that report *consumes* (reads and unlinks) %LOCALAPPDATA%\AMDownloader\
        # update-pending.json; a completed auto-install writes a new marker there and the real
        # launch_swap spawns the PowerShell helper that appends update.log. Left alone, every
        # window built below silently rewrites the developer's own profile. Redirect the marker
        # store into this test's scratch dir and keep the process launch out of the test.
        self.pending_marker = self.tmp / "update-pending.json"
        self.update_log = self.tmp / "update.log"
        marker_paths = patch.object(update_mod, "pending_update_path",
                                    return_value=self.pending_marker)
        marker_paths.start()
        self.addCleanup(marker_paths.stop)
        log_paths = patch.object(update_mod, "update_log_path", return_value=self.update_log)
        log_paths.start()
        self.addCleanup(log_paths.stop)
        # note_pending_update stays a record, not a write; launch_swap never starts a process.
        self.pending_notes = []
        notes = patch.object(update_mod, "note_pending_update",
                             side_effect=self.pending_notes.append)
        notes.start()
        self.addCleanup(notes.stop)
        self.swap_calls = []

        def record_swap(portable, downloaded, target):
            self.swap_calls.append((portable, downloaded, target))
            return str(self.tmp / "amdl-apply-update.ps1")

        swaps = patch.object(update_mod, "launch_swap", side_effect=record_swap)
        swaps.start()
        self.addCleanup(swaps.stop)
        self.server = self.serve(size=2 * 1024 * 1024)
        self.settings = Settings(
            default_folder=str(self.tmp / "downloads"),
            max_conns=6,
            max_concurrent=2,
            theme="light",
            clipboard_monitor=False,
            start_with_windows=False,
            close_to_tray=True,
            browser_api=True,
            api_port=free_port(),
            api_token="test-token-1234"
        )
        self.bus = EventBus()
        self.controller = DownloadController(bus=self.bus, settings=self.settings, db_path=self.tmp / "state.db")
        self.controller.start()
        self.root = tk.Tk()
        self.root.withdraw()
        self._root_destroy_attempted = False
        self._root_destroy_count = 0
        self._teardown_done = False
        original_destroy = self.root.destroy

        def tracked_destroy():
            self._root_destroy_attempted = True
            self._root_destroy_count += 1
            self._pending_after_at_destroy = self.root.tk.splitlist(
                self.root.tk.call("after", "info"))
            return original_destroy()

        self.root.destroy = tracked_destroy
        self.window = MainWindow(self.root, self.controller, self.settings)
        self.addCleanup(self._teardown)

    def _teardown(self):
        if self._teardown_done:
            return
        self._teardown_done = True
        first_error = None
        try:
            self.window.close()
        except Exception as exc:
            first_error = exc
        if not self._root_destroy_attempted:
            # A failed close may have bypassed MainWindow's timer drains. Preserve
            # its bounded retry behavior before destroying Tcl's registered commands.
            for _ in range(10):
                try:
                    pending_ids = self.root.tk.splitlist(self.root.tk.call("after", "info"))
                except tk.TclError:
                    break
                if not pending_ids:
                    break
                for callback_id in pending_ids:
                    try:
                        self.root.after_cancel(callback_id)
                    except tk.TclError:
                        continue
                    except Exception as exc:
                        if first_error is None:
                            first_error = exc
            try:
                self.root.destroy()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        for cleanup in (lambda: self.controller.close(timeout=5.0), self.bus.close):
            try:
                cleanup()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def test_teardown_destroys_root_once(self):
        calls = []
        original_close = self.window.close

        def close_then_fail():
            original_close()
            raise RuntimeError("after destroy")

        self.window.close = close_then_fail
        with self.assertRaisesRegex(RuntimeError, "after destroy"):
            self._teardown()
        self.assertTrue(self._root_destroy_attempted)
        self.assertEqual(self._root_destroy_count, 1)
        self.assertTrue(self._teardown_done)

    def test_teardown_fallback_and_cleanup_attempts_surface_first_error(self):
        self.root.after(60_000, lambda: None)
        self.window.close = lambda: (_ for _ in ()).throw(RuntimeError("close failed"))
        attempted = []
        original_controller_close = self.controller.close

        def close_controller(timeout=5.0):
            attempted.append("controller")
            original_controller_close(timeout=timeout)

        self.controller.close = close_controller
        self.bus.close = lambda: attempted.append("bus")
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            self._teardown()
        self.assertTrue(self._root_destroy_attempted)
        self.assertEqual(self._pending_after_at_destroy, ())
        self.assertEqual(attempted, ["controller", "bus"])

    def pump_until_state(self, wanted, seconds=25.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.root.update()
            self.window.pump.pump_once()
            time.sleep(0.02)
            rows = self.window.tree.get_children()
            for row in rows:
                values = self.window.tree.item(row, "values")
                state = str(values[6]).lower()
                if state == wanted:
                    return values
        return None

    # -- helpers for the selection / sidebar tests -------------------------

    def _view(self, download_id, state, size=1024 * 1024):
        return DownloadView(
            id=download_id,
            name=f"{download_id}.bin",
            path=str(self.tmp / "downloads" / f"{download_id}.bin"),
            url=f"https://example.com/{download_id}.bin",
            host="example.com",
            size=size,
            downloaded=0,
            state=state,
            conns=4,
        )

    def _mixed_rows(self):
        return (
            self._view("a", "active"),
            self._view("b", "queued"),
            self._view("c", "paused"),
            self._view("d", "complete"),
            self._view("e", "failed"),
            self._view("f", "canceled"),
        )

    def _use_fake_rows(self, *views, failures=None):
        return _FakeRows(self, views, failures)

    def _enabled(self, button_key):
        return "disabled" not in self.window.buttons[button_key].state()

    def _category_text(self, key):
        return self.window.category_tree.item(key, "text")

    def _select_category(self, key):
        self.window.category_tree.selection_set(key)
        self.window.category_tree.event_generate("<<TreeviewSelect>>")

    # -- helpers for the automatic-update tests ----------------------------

    def _release(self, version="99.0.0"):
        """A release carrying both artifacts, so the portable/installed gate always passes."""
        return update_mod.Release(
            version=version,
            page_url=f"https://example.invalid/tag/{version}",
            portable_url=f"https://example.invalid/AMDownloader-{version}-portable.exe",
            setup_url=f"https://example.invalid/AMDownloader-{version}-setup.zip",
        )

    def _wait_for(self, predicate, seconds=10.0):
        """Bounded Tk pump, same shape as pump_until_state; stops cleanly if the window closed."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate():
                return True
            try:
                self.root.update()
            except tk.TclError:  # an auto-install closed (and destroyed) the window
                break
            time.sleep(0.02)
        return predicate()

    def _capture_auto_threads(self):
        """Records every amdl-update-auto thread the window starts and joins them at teardown.

        Registered after a test's patches, so unittest's LIFO cleanups stop those patches only
        once no worker is still running: a worker left alive past the patch would call the real
        update.prepare and reach the network.
        """
        started = []
        original_start = threading.Thread.start

        def capture_start(thread, *args, **kwargs):
            if thread.name == AUTO_UPDATE_THREAD:
                started.append(thread)
            return original_start(thread, *args, **kwargs)

        threading.Thread.start = capture_start

        def restore():
            for thread in started:
                thread.join(5.0)
                if thread.is_alive():
                    raise AssertionError(f"{AUTO_UPDATE_THREAD} outlived the test")
            threading.Thread.start = original_start

        self.addCleanup(restore)
        return started

    def _answer_prompt_with(self, text_key):
        """Answers the real restart dialog by invoking one of its buttons, no nested Tk loop.

        Returns [(dialog, body text)] for every prompt the window actually presented.
        """
        prompts = []

        def fake_wait(dialog):
            prompts.append((dialog, dialog_text(dialog)))
            button = find_button(dialog, TEXT[text_key])
            if button is None:
                raise AssertionError(f"restart dialog has no {TEXT[text_key]!r} button")
            button.invoke()

        patcher = patch.object(self.root, "wait_window", fake_wait)
        patcher.start()
        self.addCleanup(patcher.stop)
        return prompts

    def _build_second_window(self):
        """A second MainWindow over the same root, with close() reduced to the closed flag.

        Lets a test drive the construction-time marker report for real without the window's
        own shutdown destroying this test's Tk interpreter early.
        """
        settings = replace(self.settings, browser_api=False)
        with patch.object(MainWindow, "close", lambda window: setattr(window, "_closed", True)):
            second = MainWindow(self.root, self.controller, settings)

        def cleanup():
            try:
                second.pump.stop()
            except Exception:
                pass
            for attr in ("_refresh_id", "_update_poll_id", "_clipboard_after_id"):
                callback_id = getattr(second, attr, None)
                setattr(second, attr, None)
                if callback_id is not None:
                    try:
                        self.root.after_cancel(callback_id)
                    except tk.TclError:
                        pass

        self.addCleanup(cleanup)
        return second

    def test_window_shows_and_completes_a_download(self):
        self.controller.add(self.server.url("/file.bin"))
        values = self.pump_until_state("complete")
        self.assertIsNotNone(values, f"Expected download to reach 'complete' state. Tree contents: {self.window.tree.get_children()}")
        self.assertEqual(len(self.window.tree.get_children()), 1)
        downloaded = self.tmp / "downloads" / "file.bin"
        self.assertTrue(downloaded.exists())
        self.assertEqual(downloaded.stat().st_size, 2 * 1024 * 1024)

    def test_browser_api_is_served_by_the_window(self):
        self.assertIsNotNone(self.window._api)
        self.assertTrue(self.window._api.running)
        self.assertEqual(self.window._api.port, self.settings.api_port)

    def test_api_callback_does_not_retain_window_and_tracks_default_folder(self):
        callback = self.window._api._on_add
        self.assertIsInstance(callback, _ApiAddCallback)
        self.assertNotIsInstance(getattr(callback, "__self__", None), MainWindow)
        self.assertIs(callback, self.window._api_callback)
        self.assertIs(self.window._api._on_add, callback)
        self.assertFalse(any(isinstance(value, (tk.Tk, tk.Misc, MainWindow))
                             for value in vars(callback).values()))

        calls = []
        original_add = self.controller.add
        self.controller.add = lambda url, **kwargs: calls.append((url, kwargs))
        try:
            callback("https://example.com/a", "a.bin", None, "https://example.com/page")
            callback("https://example.com/b", None, "D:/explicit", None)
            callback.set_default_folder("D:/latest")
            callback("https://example.com/c", None, None, "https://example.com/ref")
        finally:
            self.controller.add = original_add
        self.assertEqual(calls, [
            ("https://example.com/a", {"folder": self.settings.default_folder,
                                         "filename": "a.bin",
                                         "referer": "https://example.com/page"}),
            ("https://example.com/b", {"folder": "D:/explicit", "filename": None,
                                         "referer": None}),
            ("https://example.com/c", {"folder": "D:/latest", "filename": None,
                                         "referer": "https://example.com/ref"}),
        ])

    def test_startup_update_notification_is_marshaled_to_tk_thread(self):
        class Release:
            is_newer = True
            version = "99.0.0"

        finished = threading.Event()
        worker_ident = []
        seen = {}

        def check(timeout=10.0, **kwargs):
            seen.update(kwargs)
            seen["timeout"] = timeout
            worker_ident.append(threading.get_ident())
            finished.set()
            return Release()

        update_mod.check = check
        self.window.settings.proxy = "http://127.0.0.1:7897"
        self.window.settings.proxy_password = "startup-secret"
        main_ident = threading.get_ident()
        handled = []
        show_message = self.window._show_message

        def record(message):
            handled.append(threading.get_ident())
            show_message(message)

        self.window._show_message = record
        targets = []
        original_start = threading.Thread.start

        def capture_start(thread, *args, **kwargs):
            if thread.name == "amdl-update-startup":
                targets.append(thread._target)
            return original_start(thread, *args, **kwargs)

        threading.Thread.start = capture_start
        try:
            self.window._check_updates_on_start()
        finally:
            threading.Thread.start = original_start
        worker = targets[0]
        self.assertIsNotNone(worker)
        self.assertNotIn("self", worker.__code__.co_freevars)
        self.assertTrue(all(cell.cell_contents is not self.window
                            for cell in (worker.__closure__ or ())))
        deadline = time.monotonic() + 3
        while not handled and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)

        self.assertTrue(finished.wait(1), "update-check worker did not finish")
        self.assertEqual(len(handled), 1)
        self.assertEqual(handled[0], main_ident)
        self.assertNotEqual(worker_ident[0], main_ident)
        self.assertIn("99.0.0", self.window._message)
        # The startup check must reach GitHub through the configured proxy, password included.
        self.assertEqual(seen["timeout"], 6.0)
        self.assertEqual(seen["proxy_setting"], "http://127.0.0.1:7897",
                         "the startup check dropped the proxy setting")
        self.assertEqual(seen["proxy_password"], "startup-secret",
                         "the startup check dropped the proxy password")

    # -- automatic update: startup download --------------------------------

    def test_newer_release_downloads_on_the_auto_update_thread(self):
        """A newer release at startup silently starts the asset download off the Tk thread."""
        release = self._release()
        handoff = (False, self.tmp / "AMDownloader-update.zip", self.tmp / "AMDownloader.exe")
        seen = {}

        def fake_prepare(target, **kwargs):
            seen["release"] = target
            seen.update(kwargs)
            kwargs["progress"](1024 * 1024, 4 * 1024 * 1024)
            return handoff

        update_mod.check = lambda timeout=10.0, **kwargs: release
        self.window.settings.proxy = "http://127.0.0.1:7897"
        self.window.settings.proxy_password = "thread-secret"
        # The prompt itself belongs to the ask-mode test; it must not block this pump.
        with patch.object(update_mod, "prepare", side_effect=fake_prepare) as prepare, \
                patch.object(self.window, "_prompt_restart", return_value=False):
            started = self._capture_auto_threads()
            self.window._check_updates_on_start()
            self.assertTrue(self._wait_for(lambda: self.window._update_phase == "ready"),
                            f"auto update never reached ready (phase {self.window._update_phase})")

        self.assertEqual(len(started), 1, f"expected exactly one {AUTO_UPDATE_THREAD} thread")
        self.assertEqual(started[0].name, AUTO_UPDATE_THREAD)
        self.assertEqual(prepare.call_count, 1)
        self.assertIs(seen["release"], release)
        self.assertEqual(seen["proxy_setting"], "http://127.0.0.1:7897",
                         "the configured proxy did not reach the update download")
        self.assertEqual(seen["proxy_password"], "thread-secret",
                         "the configured proxy password did not reach the update download")
        self.assertTrue(callable(seen["progress"]))
        self.assertIs(seen["cancel"], self.window._update_cancel,
                      "the worker is not tied to the window's shutdown event")
        self.assertIn("99.0.0", self.window._message)
        self.assertIn("25.0%", self.window._message)
        self.window._update_status()
        self.assertIn("99.0.0", self.window._status_var.get())
        self.assertIn("25.0%", self.window._status_var.get())

    # -- automatic update: ask mode ----------------------------------------

    def test_ask_mode_prompts_once_and_answering_later_never_restarts(self):
        release = self._release()
        handoff = (False, self.tmp / "AMDownloader-update.zip", self.tmp / "AMDownloader.exe")
        update_mod.check = lambda timeout=10.0, **kwargs: release
        self.assertEqual(self.window.settings.auto_update, "ask",
                         "ask must remain the default update mode")

        prompts = self._answer_prompt_with("update_restart_later")
        with patch.object(update_mod, "prepare", return_value=handoff):
            self._capture_auto_threads()
            self.window._check_updates_on_start()
            self.assertTrue(self._wait_for(lambda: len(prompts) == 1),
                            "the restart prompt never appeared once the update was ready")

        dialog, body = prompts[0]
        self.assertIn("99.0.0", body, "the prompt does not name the version being installed")
        self.assertFalse(dialog.winfo_exists(), "the prompt was left open after answering")
        self.assertEqual(self.window._update_phase, "ready")
        self.assertEqual(self.swap_calls, [], "answering Later must not hand off to the swap script")
        self.assertEqual(self.pending_notes, [])
        self.assertFalse(self.window._closed)

        # A second ready event for the same update must not ask the user again.
        self.window._handle_update_event(("ready", handoff))
        self.assertEqual(len(prompts), 1, "the restart prompt appeared more than once")

    # -- automatic update: auto mode ---------------------------------------

    def test_auto_mode_installs_without_asking_while_the_queue_is_idle(self):
        release = self._release()
        handoff = (True, self.tmp / "AMDownloader-update.exe", self.tmp / "AMDownloader.exe")
        self.window.settings.auto_update = "auto"

        prompts = self._answer_prompt_with("update_restart_later")
        with patch.object(update_mod, "prepare", return_value=handoff):
            started = self._capture_auto_threads()
            self.window._handle_update_event(("release", release))
            self.assertEqual(len(started), 1)
            self.assertTrue(self._wait_for(lambda: self.window._closed),
                            "auto mode never completed the hand-off")

        self.assertEqual(prompts, [], "auto mode asked the user instead of installing")
        self.assertEqual(self.swap_calls, [handoff],
                         "launch_swap did not receive the prepare() hand-off tuple")
        self.assertEqual(self.pending_notes, [release.version],
                         "the next start was not told which version to expect")
        self.assertEqual(self.window._update_phase, "installing")

    def test_auto_mode_defers_over_a_busy_queue_and_installs_when_it_clears(self):
        rows = self._use_fake_rows(self._view("a", "active"))
        release = self._release()
        handoff = (False, self.tmp / "AMDownloader-update.zip", self.tmp / "AMDownloader.exe")
        self.window.settings.auto_update = "auto"
        self.window._prompt_restart = lambda: self.fail("auto mode must not prompt")

        messages = []
        original_show = self.window._show_message

        def record(message):
            messages.append(message)
            original_show(message)

        self.window._show_message = record
        with patch.object(update_mod, "prepare", return_value=handoff):
            self._capture_auto_threads()
            self.window._handle_update_event(("release", release))
            self.assertTrue(self._wait_for(lambda: self.window._update_phase == "deferred"),
                            "an active download did not defer the install")

        self.assertEqual(self.swap_calls, [], "the swap started while a download was active")
        self.assertEqual(messages.count(TEXT["update_deferred"]), 1)
        # Still busy: another retry neither repeats the notice nor installs.
        self.window._try_auto_install()
        self.assertEqual(messages.count(TEXT["update_deferred"]), 1,
                         "the deferred notice was repeated on every retry")
        self.assertEqual(self.swap_calls, [])
        # Once the queue is clear the same ready hand-off installs on its own.
        rows.views = [self._view("a", "complete")]
        self.window._try_auto_install()
        self.assertEqual(self.swap_calls, [handoff])
        self.assertEqual(self.pending_notes, [release.version])
        self.assertEqual(self.window._update_phase, "installing")
        self.assertTrue(self.window._closed)

    # -- automatic update: reporting the result of the last hand-off --------

    def test_pending_marker_at_construction_reports_a_successful_update(self):
        """The swap finished: the marker's version is the one now running."""
        self.pending_marker.write_text(
            json.dumps({"version": __version__, "from": "0.4.0"}), encoding="utf-8")
        window = self._build_second_window()

        self.assertEqual(window._message, TEXT["update_updated"].format(version=__version__))
        self.assertFalse(self.pending_marker.exists(), "the marker survived the report")
        self.assertEqual(self.swap_calls, [])
        self.assertEqual(self.pending_notes, [])

    def test_pending_marker_with_a_failed_swap_names_the_update_log(self):
        """The marker names a version still newer than this run: the swap helper failed.

        update_rollback_failed points the user at update.log, and the path it shows must be
        the redirected one, never a path this suite invented.
        """
        self.update_log.write_text("FAILED the installer exited 1\n", encoding="utf-8")
        self.pending_marker.write_text(
            json.dumps({"version": "99.0.0", "from": __version__}), encoding="utf-8")
        self.window._report_pending_update_result()  # the last step of MainWindow.__init__

        self.assertEqual(
            self.window._message,
            TEXT["update_rollback_failed"].format(version="99.0.0", log=str(self.update_log)))
        self.assertIn("FAILED the installer exited 1", self.update_log.read_text(encoding="utf-8"))
        self.assertFalse(self.pending_marker.exists(), "the marker survived the report")
        self.assertNotIn(str(appdata_dir(create=False)), self.window._message,
                         "the report leaked the real profile directory")

    # -- automatic update: shutdown and failure ----------------------------

    def test_close_signals_the_auto_update_cancel_event(self):
        self.assertFalse(self.window._update_cancel.is_set())
        self.window.close()
        self.assertTrue(self.window._update_cancel.is_set(),
                        "closing the window leaves the background update downloading")

    def test_update_menu_forwards_both_proxy_fields_to_the_dialog(self):
        """The manual Update dialog must get the same proxy pair the background paths get."""
        seen = {}

        class FakeDialog:
            def __init__(self, parent, on_install, proxy_setting="", proxy_password=""):
                seen["parent"] = parent
                seen["on_install"] = on_install
                seen["proxy_setting"] = proxy_setting
                seen["proxy_password"] = proxy_password
                self.window = None

        self.window.settings.proxy = "http://127.0.0.1:7897"
        self.window.settings.proxy_password = "menu-secret"
        with patch.object(self.window.root, "wait_window", lambda _w: None), \
                patch("amdownloader.ui.main_window.UpdateDialog", FakeDialog):
            self.window._on_update()

        self.assertIs(seen["parent"], self.root)
        # Bound methods are re-created on each attribute access, so compare by equality, not identity.
        self.assertEqual(seen["on_install"], self.window.close)
        self.assertEqual(seen["proxy_setting"], "http://127.0.0.1:7897",
                         "_on_update dropped the proxy setting")
        self.assertEqual(seen["proxy_password"], "menu-secret",
                         "_on_update dropped the proxy password")

    def test_download_failure_sets_failed_and_shows_the_headline(self):
        release = self._release()
        failure = update_mod.UpdateConnectError("no route to the release CDN")

        with patch.object(update_mod, "prepare", side_effect=failure):
            self._capture_auto_threads()
            self.window._handle_update_event(("release", release))
            self.assertTrue(self._wait_for(lambda: self.window._update_phase == "failed"),
                            "the worker's error never reached the Tk thread")

        self.assertEqual(self.window._message,
                         TEXT["update_auto_failed"].format(message=TEXT["update_failed_connect"]))
        self.assertEqual(self.swap_calls, [])
        self.assertEqual(self.pending_notes, [])
        self.assertFalse(self.window._closed)

    def test_startup_phase_error_stays_silent(self):
        """A failed launch-time check is normal (offline); it must not bother the user."""
        shown = []
        self.window._show_message = shown.append

        with patch("amdownloader.ui.main_window.messagebox.showerror") as show_error, \
                patch("amdownloader.ui.main_window.messagebox.showwarning") as show_warning:
            self.window._handle_update_event(("error", update_mod.UpdateTransferError("offline")))

        self.assertEqual(shown, [], "a startup-phase failure was surfaced to the user")
        show_error.assert_not_called()
        show_warning.assert_not_called()
        self.assertEqual(self.window._update_phase, "idle")
        self.assertEqual(self.window._message, "")
        self.window._update_status()
        self.assertNotIn("update", self.window._status_var.get().lower())

    def test_settings_dialog_round_trips(self):
        dialog = SettingsDialog(self.root, self.settings)
        dialog._folder_var.set(str(self.tmp / "other"))
        dialog._conns_var.set("12")
        dialog._concurrent_var.set("4")
        dialog._theme_var.set("Dark")
        dialog._on_ok()
        self.assertIsNotNone(dialog.result)
        self.assertEqual(dialog.result.max_conns, 12)
        self.assertEqual(dialog.result.max_concurrent, 4)
        self.assertEqual(dialog.result.theme, "dark")
        self.assertEqual(dialog.result.api_token, "test-token-1234")
        self.assertFalse(dialog.window.winfo_exists())
        self.assertIsNone(dialog._folder_var)
        self.assertIsNone(dialog._error_var)
        gc.collect()

    def test_settings_dialog_cancel_releases_variables(self):
        dialog = SettingsDialog(self.root, self.settings)
        dialog._on_cancel()
        self.assertIsNone(dialog.result)
        self.assertFalse(dialog.window.winfo_exists())
        self.assertIsNone(dialog._folder_var)
        self.assertIsNone(dialog._error_var)
        gc.collect()

    def test_close_releases_the_api_port(self):
        port = self.settings.api_port
        self.window.close()
        # A connect attempt is the honest check: Windows SO_REUSEADDR can bind an in-use port
        # and would make a bind-based assertion pass while the listener is still alive.
        probe = socket.socket()
        probe.settimeout(1.0)
        try:
            self.assertNotEqual(probe.connect_ex(("127.0.0.1", port)), 0,
                                "the browser API port is still accepting connections")
        finally:
            probe.close()

    def test_close_releases_owned_tk_variables_and_ignores_late_events(self):
        detail_vars = tuple(self.window._detail_vars.values())
        progress_var = self.window._progress_var
        status_var = self.window._status_var

        self.window.close()
        self.assertEqual(self.window._detail_vars, {})
        self.assertIsNone(self.window._progress_var)
        self.assertIsNone(self.window._status_var)
        self.window.close()  # idempotent after the references have been cleared

        from amdownloader.app.events import LogLine
        self.window.handle_event(LogLine(message="late event"))
        # A Treeview selection event may already be queued when close destroys the UI.
        # Directly exercise its callback and the UI update entry points after teardown.
        self.window._on_select(object())
        self.window._update_details()
        self.window._update_status()

        del detail_vars, progress_var, status_var
        gc.collect()

    def test_close_continues_cleanup_and_surfaces_first_failure(self):
        window = self.window
        errors = []
        original_destroy = self.root.destroy
        original_api_stop = window._api.stop
        original_controller_close = window.controller.close
        original_pump_stop = window.pump.stop
        window.pump.stop = lambda: (_ for _ in ()).throw(RuntimeError("pump stop failed"))
        window._api.stop = lambda: (original_api_stop(),
                                    (_ for _ in ()).throw(RuntimeError("api stop failed")))

        def close_controller(timeout=5.0):
            errors.append("controller")
            original_controller_close(timeout=timeout)

        window.controller.close = close_controller

        pump_callback_id = window.pump._after_id
        self.assertIsNotNone(pump_callback_id)
        def failed_stop():
            original_pump_stop()
            raise RuntimeError("pump stop failed")

        window.pump.stop = failed_stop

        def destroy():
            errors.append("destroy")
            original_destroy()

        self.root.destroy = destroy
        with self.assertRaisesRegex(RuntimeError, "pump stop failed"):
            window.close()
        self.assertEqual(errors, ["controller", "destroy"])
        self.assertIsNone(window.pump._after_id)
        self.assertTrue(window._closed)
        window.close()  # closed state remains idempotent after cleanup raised

    def test_pump_stop_clears_id_even_when_tcl_cancel_fails_and_tick_is_inert(self):
        pump = self.window.pump
        callback_id = pump._after_id
        self.assertIsNotNone(callback_id)
        with patch.object(self.root, "after_cancel", side_effect=tk.TclError("cancel failed")) as cancel:
            with self.assertRaisesRegex(tk.TclError, "cancel failed"):
                pump.stop()
        cancel.assert_called_once_with(callback_id)
        self.assertTrue(pump._stopped)
        self.assertIsNone(pump._after_id)
        with patch.object(pump, "pump_once", side_effect=AssertionError("stopped pump dispatched")):
            pump._tick()
        self.assertIsNone(pump._after_id)

    def test_close_cancels_pending_clipboard_offer_and_late_callback_noops(self):
        window = self.window
        callback = lambda: window._offer_clipboard("https://example.com/file")
        with patch.object(window.root, "after", return_value="clipboard-id") as after:
            window._check_clipboard = lambda: None
            window._clipboard_after_id = "clipboard-id"
            original_after_cancel = window.root.after_cancel
            with patch.object(window.root, "after_cancel",
                              side_effect=original_after_cancel) as cancel:
                original_offer = window._on_add
                window._on_add = lambda **kwargs: self.fail("late clipboard offer opened dialog")
                window.close()
                cancel.assert_any_call("clipboard-id")
                window._offer_clipboard("https://example.com/file")
                self.assertFalse(window._clipboard_busy)
                window._on_add = original_offer

    def test_close_cancels_untracked_root_timer_before_destroy(self):
        self.root.after(60_000, lambda: None)
        self.window.close()
        self.assertEqual(self._pending_after_at_destroy, ())

    def test_close_drains_timer_scheduled_during_controller_shutdown(self):
        timer_ids = []
        original_close = self.controller.close
        original_destroy = self.root.destroy

        def close_controller(timeout=5.0):
            timer_ids.append(self.root.after(60_000, lambda: None))
            original_close(timeout=timeout)

        def destroy():
            pending = self.root.tk.splitlist(self.root.tk.call("after", "info"))
            self.assertEqual(pending, ())
            return original_destroy()

        self.controller.close = close_controller
        self.root.destroy = destroy
        try:
            self.window.close()
            self.assertEqual(len(timer_ids), 1)
            self.assertNotIn(timer_ids[0], self._pending_after_at_destroy)
        finally:
            if not self._root_destroy_attempted:
                for timer_id in timer_ids:
                    try:
                        self.root.after_cancel(timer_id)
                    except tk.TclError:
                        pass

    def test_referer_reaches_the_server(self):
        self.controller.add(self.server.url("/file.bin"), filename="ref.bin",
                            referer="https://example.com/page")
        values = self.pump_until_state("complete")
        self.assertIsNotNone(values, "download did not complete")
        headers = [entry.headers.get("Referer") for entry in self.server.request_log]
        self.assertIn("https://example.com/page", headers,
                      f"no Referer reached the server; saw {headers}")


    def test_browser_api_referer_reaches_the_server(self):
        import json
        import urllib.request

        api = self.window._api
        payload = json.dumps({
            "url": self.server.url("/file.bin"),
            "filename": "api-ref.bin",
            "referer": "https://example.com/from-api",
        }).encode()
        request = urllib.request.Request(
            api.base_url + "/add", data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "X-AMDL-Token": self.settings.api_token})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
        values = self.pump_until_state("complete")
        self.assertIsNotNone(values, "download did not complete")
        headers = [entry.headers.get("Referer") for entry in self.server.request_log]
        self.assertIn("https://example.com/from-api", headers,
                      f"the API referer did not reach the server; saw {headers}")

    # -- multi-selection batch actions -------------------------------------

    def test_multi_select_pause_resume_remove_act_on_selected_rows_only(self):
        rows = self._use_fake_rows(
            self._view("a", "active"), self._view("b", "queued"),
            self._view("c", "paused"), self._view("d", "complete"))
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ("a", "b", "c", "d"))

        self.window.tree.selection_set(("a", "c"))
        self.window._on_pause()
        self.assertEqual(rows.calls["pause"], ["a"])
        self.window._on_resume()
        self.assertEqual(rows.calls["resume"], ["c"])
        with patch("amdownloader.ui.main_window.messagebox.askyesno", return_value=True):
            self.window._on_remove()
        self.assertEqual(rows.calls["remove"], ["a", "c"])
        # Unselected rows were never commanded, and each command ran exactly once.
        self.assertEqual(rows.calls["pause"], ["a"])
        self.assertEqual(rows.calls["resume"], ["c"])

    def test_toolbar_pause_button_dispatches_to_controller(self):
        rows = self._use_fake_rows(
            self._view("a", "active"), self._view("b", "queued"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a", "b"))
        self.window.tree.event_generate("<<TreeviewSelect>>")
        self.window.buttons["toolbar_pause"].invoke()
        self.assertEqual(rows.calls["pause"], ["a", "b"],
                         "the Pause toolbar button is not wired to the batch handler")

    def test_toolbar_resume_button_dispatches_to_controller(self):
        rows = self._use_fake_rows(
            self._view("c", "paused"), self._view("d", "failed"))
        self.window._sync_rows()
        self.window.tree.selection_set(("c", "d"))
        self.window.tree.event_generate("<<TreeviewSelect>>")
        self.window.buttons["toolbar_resume"].invoke()
        self.assertEqual(rows.calls["resume"], ["c", "d"],
                         "the Resume toolbar button is not wired to the batch handler")

    def test_toolbar_remove_button_dispatches_to_controller(self):
        rows = self._use_fake_rows(self._view("a", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a",))
        self.window.tree.event_generate("<<TreeviewSelect>>")
        with patch("amdownloader.ui.main_window.messagebox.askyesno") as ask:
            self.window.buttons["toolbar_remove"].invoke()
        ask.assert_not_called()
        self.assertEqual(rows.calls["remove"], ["a"],
                         "the Remove toolbar button is not wired to the batch handler")

    def test_batch_remove_asks_for_confirmation_before_deleting(self):
        rows = self._use_fake_rows(
            self._view("a", "complete"), self._view("b", "paused"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a", "b"))
        self.window.tree.event_generate("<<TreeviewSelect>>")

        with patch("amdownloader.ui.main_window.messagebox.askyesno",
                   return_value=False) as ask:
            self.window.buttons["toolbar_remove"].invoke()
        ask.assert_called_once()
        self.assertIn("2", ask.call_args.args[1],
                      "the confirmation does not name the selection count")
        self.assertEqual(rows.calls["remove"], [],
                         "answering No still removed the downloads")

        with patch("amdownloader.ui.main_window.messagebox.askyesno",
                   return_value=True) as ask:
            self.window.buttons["toolbar_remove"].invoke()
        ask.assert_called_once()
        self.assertEqual(rows.calls["remove"], ["a", "b"],
                         "answering Yes did not remove every selected id")

    def test_batch_actions_cover_every_matching_row(self):
        rows = self._use_fake_rows(
            self._view("a", "active"), self._view("b", "queued"),
            self._view("c", "paused"), self._view("d", "failed"),
            self._view("e", "canceled"), self._view("f", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a", "b", "c", "d", "e", "f"))

        self.window._on_pause()
        self.assertEqual(rows.calls["pause"], ["a", "b"])
        self.window._on_resume()
        self.assertEqual(rows.calls["resume"], ["c", "d", "e"])
        with patch("amdownloader.ui.main_window.messagebox.askyesno", return_value=True):
            self.window._on_remove()
        self.assertEqual(rows.calls["remove"], ["a", "b", "c", "d", "e", "f"])

    def test_batch_action_continues_after_one_controller_rejection(self):
        rows = self._use_fake_rows(
            self._view("a", "active"), self._view("b", "queued"),
            failures={"pause": {"a": RuntimeError("cannot pause")}})
        self.window._sync_rows()
        self.window.tree.selection_set(("a", "b"))

        self.window._on_pause()
        self.assertEqual(rows.calls["pause"], ["a", "b"],
                         "one rejection aborted the rest of the batch")
        self.assertIn("cannot pause", self.window._message)
        self.assertIn(TEXT["toolbar_pause"], self.window._message)

    def test_multi_selection_enables_buttons_for_any_matching_row(self):
        self._use_fake_rows(self._view("a", "active"), self._view("b", "paused"),
                            self._view("c", "complete"))
        self.window._sync_rows()
        self.assertFalse(self._enabled("toolbar_pause"))
        self.assertFalse(self._enabled("toolbar_resume"))
        self.assertFalse(self._enabled("toolbar_remove"))

        self.window.tree.selection_set(("a", "b"))
        self.window._on_select()
        self.assertTrue(self._enabled("toolbar_pause"))
        self.assertTrue(self._enabled("toolbar_resume"))
        self.assertTrue(self._enabled("toolbar_remove"))

        self.window.tree.selection_set(("c",))
        self.window._on_select()
        self.assertFalse(self._enabled("toolbar_pause"))
        self.assertFalse(self._enabled("toolbar_resume"))
        self.assertTrue(self._enabled("toolbar_remove"))

    def test_multi_selection_details_hint_reports_count_and_totals(self):
        self._use_fake_rows(self._view("a", "active", size=2 * 1024 * 1024),
                            self._view("b", "paused", size=1024 * 1024))
        self.window._sync_rows()
        self.window._live["a"] = Progress(download_id="a", downloaded=512,
                                          total=2 * 1024 * 1024, speed=1024 * 1024,
                                          active_workers=4)
        self.window.tree.selection_set(("a", "b"))
        self.window._update_details()

        hint = self.window._detail_hint.cget("text")
        self.assertIn("2 selected", hint)
        self.assertIn("3.0 MB", hint)
        self.assertIn("1.0 MB/s", hint)
        for variable in self.window._detail_vars.values():
            self.assertEqual(variable.get(), TEXT["not_available"])

        self.window.tree.selection_set(("a",))
        self.window._update_details()
        self.assertEqual(self.window._detail_hint.cget("text"), "")
        self.assertEqual(self.window._detail_vars["file"].get(), "a.bin")

        self.window.tree.selection_remove(*self.window.tree.selection())
        self.window._update_details()
        self.assertEqual(self.window._detail_hint.cget("text"), TEXT["details_none"])

    def test_multi_details_speed_ignores_paused_rows(self):
        self._use_fake_rows(self._view("a", "active", size=1024),
                            self._view("b", "paused", size=1024))
        self.window._sync_rows()
        self.window._live["a"] = Progress(download_id="a", downloaded=0, total=1024,
                                          speed=1024 * 1024, active_workers=4)
        # A paused row keeps its last sample; it must not inflate the reported speed.
        self.window._live["b"] = Progress(download_id="b", downloaded=0, total=1024,
                                          speed=10 * 1024 * 1024, active_workers=0)
        self.window.tree.selection_set(("a", "b"))
        self.window._update_details()

        hint = self.window._detail_hint.cget("text")
        self.assertIn("speed 1.0 MB/s", hint,
                      f"paused row speed was summed into the batch hint: {hint}")

    def test_control_a_selects_every_visible_row(self):
        self._use_fake_rows(*self._mixed_rows())
        self.window._sync_rows()
        self.assertIn("on_select_all", self.window.tree.bind("<Control-a>"))

        self._select_category("active")
        self.assertEqual(self.window.tree.get_children(), ("a",))
        self.assertEqual(self.window._on_select_all(), "break")
        self.assertEqual(set(self.window.tree.selection()), {"a"},
                         "Ctrl+A selected a row the filter hides")

        self._select_category("all")
        self.window._on_select_all()
        self.assertEqual(set(self.window.tree.selection()),
                         {"a", "b", "c", "d", "e", "f"})

    # -- category sidebar --------------------------------------------------

    def test_sidebar_filters_rows_and_shows_counts(self):
        rows = self._use_fake_rows(*self._mixed_rows())
        self.window._sync_rows()
        self.assertEqual(rows.list_calls, 1, "one snapshot per refresh, not two")
        self.assertEqual(self._category_text("all"), "All (6)")
        self.assertEqual(self._category_text("active"), "Active (1)")
        self.assertEqual(self._category_text("queued"), "Queued (1)")
        self.assertEqual(self._category_text("paused"), "Paused (1)")
        self.assertEqual(self._category_text("completed"), "Completed (1)")
        self.assertEqual(self._category_text("failed"), "Failed (2)")

        self._select_category("active")
        self.assertEqual(self.window.tree.get_children(), ("a",))
        self.assertEqual(rows.list_calls, 1, "filtering re-read the controller")
        self.assertEqual(rows.calls, {"pause": [], "resume": [], "remove": []},
                         "filtering must not command the controller")

        self._select_category("failed")
        self.assertEqual(self.window.tree.get_children(), ("e", "f"))
        self._select_category("all")
        self.assertEqual(self.window.tree.get_children(),
                         ("a", "b", "c", "d", "e", "f"))

    def test_category_tree_selection_event_filters_table(self):
        """Drives the real widget + <<TreeviewSelect>> binding, not the handler directly."""
        self._use_fake_rows(*self._mixed_rows())
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(),
                         ("a", "b", "c", "d", "e", "f"))

        self.window.category_tree.selection_set("paused")
        self.window.category_tree.event_generate("<<TreeviewSelect>>")
        self.assertEqual(self.window.tree.get_children(), ("c",),
                         "the <<TreeviewSelect>> binding is missing or not filtering")

        self.window.category_tree.selection_set("failed")
        self.window.category_tree.event_generate("<<TreeviewSelect>>")
        self.assertEqual(self.window.tree.get_children(), ("e", "f"))

    def test_refresh_preserves_selection_for_rows_still_visible(self):
        rows = self._use_fake_rows(*self._mixed_rows())
        self.window._sync_rows()
        self.window.tree.selection_set(("b",))
        self.window._on_select()
        self.assertEqual(self.window._detail_vars["file"].get(), "b.bin")

        rows.views = [self._view("b", "active"), self._view("a", "active"),
                      self._view("c", "paused")]
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ("b", "a", "c"))
        self.assertEqual(set(self.window.tree.selection()), {"b"},
                         "a refresh dropped a selection that is still visible")
        self.assertEqual(self.window._detail_vars["file"].get(), "b.bin")
        self.assertEqual(self.window._detail_vars["state"].get(), "Downloading")

    def test_sidebar_filter_follows_state_changes_and_keeps_live_rows(self):
        rows = self._use_fake_rows(*self._mixed_rows())
        self.window._sync_rows()
        self._select_category("paused")
        self.assertEqual(self.window.tree.get_children(), ("c",))

        self.window._live["b"] = Progress(download_id="b", downloaded=1, total=2, speed=0.0)
        rows.views = [self._view("a", "paused"), self._view("b", "queued"),
                      self._view("c", "active"), self._view("d", "complete"),
                      self._view("e", "failed"), self._view("f", "canceled")]
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ("a",),
                         "a row that started matching the filter did not appear")
        self.assertEqual(self._category_text("paused"), "Paused (1)")
        self.assertEqual(self._category_text("active"), "Active (1)")
        self.assertIn("b", self.window._live,
                      "a filtered-out row lost its progress sample")

        rows.views = [self._view("a", "active"), self._view("c", "active"),
                      self._view("d", "complete"), self._view("e", "failed"),
                      self._view("f", "canceled")]
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), (),
                         "a row that stopped matching the filter stayed visible")
        self.assertEqual(self._category_text("paused"), "Paused (0)")
        self.assertEqual(self.window._detail_hint.cget("text"), TEXT["details_none"])
        self.assertFalse(self._enabled("toolbar_remove"))
        self.assertNotIn("b", self.window._live,
                         "a row gone from the controller kept its progress sample")


class QueueBusyTests(unittest.TestCase):
    """The guard that stops an automatic restart in front of live downloads (no Tk needed)."""

    def _views(self, *states):
        return [SimpleNamespace(state=state) for state in states]

    def test_every_state_has_a_fixed_answer(self):
        for state in ("active", "queued"):
            self.assertTrue(queue_is_busy(self._views(state)), f"{state} must block a restart")
        for state in ("paused", "complete", "failed", "canceled", "removed", ""):
            self.assertFalse(queue_is_busy(self._views(state)), f"{state} must not block")

    def test_empty_queue_and_rows_without_a_state_are_not_busy(self):
        self.assertFalse(queue_is_busy([]))
        self.assertFalse(queue_is_busy([SimpleNamespace(name="no state attribute")]))

    def test_one_busy_row_out_of_many_blocks(self):
        self.assertTrue(queue_is_busy(self._views("complete", "paused", "queued")))


class AutoUpdateWorkerTests(unittest.TestCase):
    """The thread body: pure marshalling, so it runs without a window at all."""

    def _run(self, prepare, release=None, cancel=None, proxy_password=""):
        results = queue.SimpleQueue()
        cancel = cancel if cancel is not None else threading.Event()
        release = release if release is not None else "release"
        with patch.object(update_mod, "prepare", side_effect=prepare) as calls:
            _auto_update_worker(release, results, "http://127.0.0.1:7897", cancel,
                                proxy_password=proxy_password)
        events = []
        while True:
            try:
                events.append(results.get_nowait())
            except queue.Empty:
                break
        return events, calls, cancel

    def test_success_publishes_one_ready_event_with_the_handoff(self):
        handoff = (True, Path("AMDownloader-update.exe"), Path("AMDownloader.exe"))

        def prepare(release, **kwargs):
            return handoff

        events, calls, cancel = self._run(prepare, proxy_password="worker-secret")

        self.assertEqual(events, [("ready", handoff)])
        self.assertEqual(calls.call_args.args, ("release",))
        self.assertEqual(calls.call_args.kwargs["proxy_setting"], "http://127.0.0.1:7897")
        self.assertEqual(calls.call_args.kwargs["proxy_password"], "worker-secret",
                         "the worker dropped the proxy password before update.prepare")
        self.assertIs(calls.call_args.kwargs["cancel"], cancel)
        self.assertTrue(callable(calls.call_args.kwargs["progress"]))

    def test_failure_publishes_an_error_event_and_never_raises_on_the_thread(self):
        failure = update_mod.UpdateConnectError("could not connect")

        def prepare(release, **kwargs):
            raise failure

        events, _, _ = self._run(prepare)

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "error")
        self.assertIs(events[0][1], failure)

    def test_progress_is_throttled_and_the_final_sample_always_gets_through(self):
        handoff = (False, Path("u.zip"), Path("AMDownloader.exe"))
        steps = [(1 * 1024 * 1024, 8 * 1024 * 1024),
                 (2 * 1024 * 1024, 8 * 1024 * 1024),
                 (8 * 1024 * 1024, 8 * 1024 * 1024)]

        def prepare(release, **kwargs):
            for done, total in steps:
                kwargs["progress"](done, total)
            return handoff

        events, _, _ = self._run(prepare)
        delivered = [event[1:] for event in events if event[0] == "progress"]

        self.assertEqual(AUTO_PROGRESS_INTERVAL_S, 0.25)
        self.assertEqual(delivered, [steps[0], steps[2]],
                         "the first and the completing sample must show, the burst must not")
        self.assertEqual(events[-1], ("ready", handoff))


if __name__ == "__main__":
    unittest.main()
