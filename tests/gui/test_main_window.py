import socket
import threading
import time
import tkinter as tk
import unittest
import gc
import json
import queue
import re
from dataclasses import replace
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
from tests.support import ServerTestCase
from amdownloader import __version__
from amdownloader.app import update as update_mod
from amdownloader.app.controller import AddResult, DownloadController, DownloadView
from amdownloader.app.events import EventBus, Progress, Finished, Failed
from amdownloader.app.settings import Settings
from amdownloader.ui.add_dialog import AddDialog, parse_url_block
from amdownloader.ui import presenters
from amdownloader.util.hashutil import normalise_digest
from amdownloader.ui.main_window import MainWindow
from amdownloader.ui.main_window import _ApiAddCallback
from amdownloader.ui.main_window import (AUTO_PROGRESS_INTERVAL_S, AUTO_UPDATE_THREAD,
                                         COLUMNS, MIN_HEIGHT, MIN_WIDTH,
                                         _auto_update_worker, _menu_state, MENU_ACTIONS,
                                         queue_is_busy)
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


def find_check(widget):
    """First ttk checkbutton under *widget* (the remove dialog's delete-file box)."""
    for child in widget.winfo_children():
        if isinstance(child, ttk.Checkbutton):
            return child
        found = find_check(child)
        if found is not None:
            return found
    return None


class _FakeRows:
    """Deterministic controller snapshot with recorded per-id command calls."""

    def __init__(self, case, views, failures=None):
        self.views = list(views)
        self.calls = {"pause": [], "resume": [], "remove": []}
        #: The ``delete_files`` flag every recorded remove call carried.
        self.delete_flags = []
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
        def command(download_id, delete_files=False):
            self.calls[kind].append(download_id)
            if kind == "remove":
                self.delete_flags.append(bool(delete_files))
            failure = self._failures.get(kind, {}).get(download_id)
            if failure is not None:
                raise failure
        return command

class _FakeTray:
    """Stand-in for TrayIcon in the GUI suite: never touches Win32, records interactions.

    ``show_balloon`` defaults to reporting False (``balloon_host`` False) so the existing
    notification tests keep exercising the transient fallback path verbatim; a single test flips
    the flag to assert the persistent-icon routing instead.
    """

    def __init__(self, tip="AM Downloader", icon_path=None,
                 menu_show="Show AM Downloader", menu_quit="Quit"):
        self.tip = tip
        self.icon_path = icon_path
        self.menu_show = menu_show
        self.menu_quit = menu_quit
        self._alive = False
        self._events: list[str] = []
        self.balloons: list[tuple[str, str]] = []
        self.stop_count = 0
        #: True => the fake claims it owns the balloon (no fallback); False => fallback used.
        self.balloon_host = False

    def start(self):
        self._alive = True
        return True

    @property
    def alive(self):
        return self._alive

    def show_balloon(self, title, text, timeout_ms=8000):
        self.balloons.append((title, text))
        return self.balloon_host and self._alive

    def drain_events(self):
        out = list(self._events)
        self._events.clear()
        return out

    def stop(self):
        self.stop_count += 1
        self._alive = False


class MainWindowTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        # No GUI test may create a real notification-area icon. Replace the class the window
        # instantiates with a recording fake before the window is built below.
        tray_patch = patch("amdownloader.ui.main_window.TrayIcon", _FakeTray)
        tray_patch.start()
        self.addCleanup(tray_patch.stop)
        # Completion notifications must never beep, thread-spawn, or run a power action in this
        # suite. The real download tests below reach the Finished path for real, so silence the
        # three module hooks every notification touches; individual tests assert on these mocks.
        for attr, target in (("beep", "_beep_finish"),
                             ("balloon", "_show_balloon_on_thread"),
                             ("queue_action", "_perform_queue_action")):
            patcher = patch(f"amdownloader.ui.main_window.{target}")
            setattr(self, attr, patcher.start())
            self.addCleanup(patcher.stop)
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
        # The window now persists geometry on close; patch the writer class-wide so no test (and
        # no teardown close) ever touches the owner's %LOCALAPPDATA%\AMDownloader\config.json.
        # Individual geometry tests assert on these recorded Settings objects.
        self.save_settings_calls = []
        save_patch = patch("amdownloader.ui.main_window.save_settings",
                           side_effect=self.save_settings_calls.append)
        save_patch.start()
        self.addCleanup(save_patch.stop)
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

    def _answer_remove_dialog(self, outcome):
        """Answers the real remove-confirmation dialog without a nested Tk loop.

        ``outcome``: ``"cancel"`` presses Cancel, ``"remove"`` confirms leaving the
        checkbox alone, ``"remove_delete"`` ticks it first.  Returns one observation
        dict per dialog presented, captured while the dialog was still alive — the
        button press destroys its widgets, so reading them afterwards is a TclError:
        ``text`` is the prompt label, ``check`` whether a delete-files box exists,
        ``disabled``/``selected`` its ttk state (``selected`` after the tick when the
        outcome says to tick it).
        """
        shown = []

        def fake_wait(dialog):
            check = find_check(dialog)
            if check is not None and outcome == "remove_delete":
                check.invoke()
            shown.append({
                "dialog": dialog,
                "text": dialog_text(dialog),
                "check": check is not None,
                "disabled": check is not None and "disabled" in check.state(),
                "selected": check is not None and check.instate(["selected"]),
            })
            label = TEXT["remove_cancel"] if outcome == "cancel" else TEXT["remove_ok"]
            button = find_button(dialog, label)
            if button is None:
                raise AssertionError(f"remove dialog has no {label!r} button")
            button.invoke()

        patcher = patch.object(self.window.root, "wait_window", fake_wait)
        patcher.start()
        self.addCleanup(patcher.stop)
        return shown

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

    # -- v0.6.1: completion notifications and queue-finish action ------------

    def test_finished_beeps_once_when_notify_on(self):
        self.window.settings.notify_on_finish = True
        self.beep.reset_mock()
        self.balloon.reset_mock()
        event = Finished(download_id="x", path=str(self.tmp / "file.bin"), size=2048,
                         sha256="0" * 64, elapsed=1.5)
        self.window.handle_event(event)
        self.assertEqual(self.beep.call_count, 1, "a finished download was not announced")
        self.assertEqual(self.balloon.call_count, 1)

    def test_finished_is_silent_when_notify_off(self):
        self.window.settings.notify_on_finish = False
        self.beep.reset_mock()
        self.balloon.reset_mock()
        event = Finished(download_id="x", path=str(self.tmp / "file.bin"), size=2048,
                         sha256="0" * 64, elapsed=1.5)
        self.window.handle_event(event)
        self.assertEqual(self.beep.call_count, 0, "notify off still beeped")
        self.assertEqual(self.balloon.call_count, 0)

    def test_failed_beeps_when_notify_on(self):
        self.window.settings.notify_on_finish = True
        self.beep.reset_mock()
        self.balloon.reset_mock()
        self.window.handle_event(Failed(download_id="x", message="boom"))
        self.assertEqual(self.beep.call_count, 1)
        self.assertEqual(self.balloon.call_count, 1)

    # -- notification-area tray icon (0.7.0) -----------------------------------

    def test_x_hides_to_tray_when_close_to_tray_and_tray_live(self):
        """With close_to_tray and a live tray, X withdraws the window and does NOT quit."""
        self.window.settings.close_to_tray = True
        self.assertTrue(self.window.tray_active)
        with patch.object(self.window, "close") as close_mock:
            self.window._on_close_request()
            self.assertEqual(self.root.state(), "withdrawn",
                             "X did not hide the window to the tray")
        close_mock.assert_not_called()

    def test_restore_event_from_tray_deiconifies_to_normal(self):
        """A queued "restore" makes a withdrawn window visible and normal again."""
        self.root.withdraw()
        self.assertEqual(self.root.state(), "withdrawn")
        self.window._tray._events.append("restore")
        self.window._poll_tray()
        self.root.update()
        self.assertEqual(self.root.state(), "normal",
                         "a tray restore did not bring the window back to normal")

    def test_quit_event_from_tray_closes_the_window(self):
        """A queued "quit" routes to close(); the poll does not reschedule after it."""
        self.window._tray._events.append("quit")
        with patch.object(self.window, "close") as close_mock:
            self.window._poll_tray()
        close_mock.assert_called_once_with()
        self.assertIsNone(self.window._tray_poll_id)

    def test_finished_balloon_routes_through_tray_not_fallback(self):
        """While the tray owns the balloon, the transient fallback must not run."""
        self.window.settings.notify_on_finish = True
        self.window._tray.balloon_host = True
        self.balloon.reset_mock()
        event = Finished(download_id="x", path=str(self.tmp / "file.bin"), size=2048,
                         sha256="0" * 64, elapsed=1.5)
        self.window.handle_event(event)
        self.assertEqual(len(self.window._tray.balloons), 1,
                         "the tray balloon was not used")
        self.assertEqual(self.balloon.call_count, 0,
                         "the fallback balloon ran while the tray was live")

    def test_close_stops_the_tray_exactly_once(self):
        """Real shutdown tears the tray down once, before the root is destroyed."""
        self.window.close()
        self.assertEqual(self.window._tray.stop_count, 1,
                         "tray.stop() was not called exactly once during close()")

    def test_tray_poll_survives_a_dead_tray(self):
        """A tray that raises while draining must never break the Tk tick."""
        def boom():
            raise RuntimeError("tray gone")
        self.window._tray.drain_events = boom
        self.window._poll_tray()
        # still rescheduled (the body is wrapped), so the UI tick is not killed
        self.assertIsNotNone(self.window._tray_poll_id)

    def test_queue_finish_quit_fires_exactly_once_across_idle_ticks(self):
        self.window.settings.on_queue_finish = "quit"
        self.window._queue_had_work = True
        self.window._queue_action_done = False
        close = patch.object(self.window, "close")
        close_mock = close.start()
        self.addCleanup(close.stop)
        # The real controller is idle here (no downloads added), so every tick is post-drain.
        for _ in range(5):
            self.window._maybe_queue_action()
        self.assertEqual(close_mock.call_count, 1,
                         "the queue-finish quit action did not fire exactly once")
        self.assertTrue(self.window._queue_action_done)

    def test_queue_finish_does_not_fire_for_a_queue_that_never_had_work(self):
        # A machine that starts with an empty queue must never auto-quit on first idle tick.
        self.window.settings.on_queue_finish = "quit"
        self.window._queue_had_work = False
        self.window._queue_action_done = False
        close = patch.object(self.window, "close")
        close_mock = close.start()
        self.addCleanup(close.stop)
        self.window._maybe_queue_action()
        self.assertEqual(close_mock.call_count, 0,
                         "an empty-never-busy queue triggered the finish action")
        self.assertFalse(self.window._queue_action_done)

    def test_queue_finish_runs_the_machine_action_once(self):
        self.window.settings.on_queue_finish = "sleep"
        self.window._queue_had_work = True
        self.window._queue_action_done = False
        self.queue_action.reset_mock()
        for _ in range(4):
            self.window._maybe_queue_action()
        self.assertEqual(self.queue_action.call_count, 1,
                         "the sleep action ran more than once across ticks")
        self.queue_action.assert_called_once_with("sleep")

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
        self._answer_remove_dialog("remove")
        self.window._on_remove()
        self.assertEqual(rows.calls["remove"], ["a", "c"])
        self.assertEqual(rows.delete_flags, [False, False])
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
        # The contract now: even a single removal confirms through the dialog, and a
        # plain confirm only untracks (no file deletion).
        shown = self._answer_remove_dialog("remove")
        self.window.buttons["toolbar_remove"].invoke()
        self.assertEqual(len(shown), 1, "the toolbar Remove skipped the confirm dialog")
        self.assertEqual(rows.calls["remove"], ["a"],
                         "the Remove toolbar button is not wired to the confirm handler")
        self.assertEqual(rows.delete_flags, [False])

    def test_batch_remove_asks_for_confirmation_before_deleting(self):
        rows = self._use_fake_rows(
            self._view("a", "complete"), self._view("b", "paused"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a", "b"))
        self.window.tree.event_generate("<<TreeviewSelect>>")

        shown = self._answer_remove_dialog("cancel")
        self.window.buttons["toolbar_remove"].invoke()
        self.assertEqual(len(shown), 1, "cancel case: no dialog was presented")
        self.assertIn("2", shown[0]["text"],
                      "the confirmation does not name the selection count")
        self.assertEqual(rows.calls["remove"], [],
                         "cancelling the dialog still removed the downloads")

        self._answer_remove_dialog("remove")
        self.window.buttons["toolbar_remove"].invoke()
        self.assertEqual(rows.calls["remove"], ["a", "b"],
                         "confirming did not remove every selected id")
        self.assertEqual(rows.delete_flags, [False, False])

    def test_remove_dialog_can_delete_files_with_user_choice(self):
        view = self._view("a", "complete")
        path = Path(view.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        rows = self._use_fake_rows(view)
        self.window._sync_rows()
        self.window.tree.selection_set(("a",))
        self._answer_remove_dialog("remove_delete")
        self.window._on_remove()
        self.assertEqual(rows.calls["remove"], ["a"])
        self.assertEqual(rows.delete_flags, [True],
                         "the dialog's delete-files choice never reached the controller")

    def test_remove_dialog_disables_delete_box_when_nothing_on_disk(self):
        # _view("a") points at a path that was never created: nothing on disk.
        rows = self._use_fake_rows(self._view("a", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a",))
        shown = self._answer_remove_dialog("remove_delete")
        self.window._on_remove()
        self.assertEqual(len(shown), 1)
        self.assertTrue(shown[0]["check"], "remove dialog has no delete-files checkbox")
        self.assertTrue(shown[0]["disabled"],
                        "the delete box must be disabled when nothing is on disk")
        # A forced toggle on the disabled box must never turn into a delete request.
        # (Tk's invoke flips even a disabled checkbutton's variable; the dialog's OK
        # handler is what re-checks the widget state, and it must win.)
        self.assertEqual(rows.calls["remove"], ["a"])
        self.assertEqual(rows.delete_flags, [False])

    def test_remove_dialog_defaults_to_unchecked(self):
        view = self._view("a", "complete")
        path = Path(view.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        rows = self._use_fake_rows(view)
        self.window._sync_rows()
        self.window.tree.selection_set(("a",))
        shown = self._answer_remove_dialog("remove")
        self.window._on_remove()
        self.assertEqual(len(shown), 1)
        self.assertTrue(shown[0]["check"], "remove dialog has no delete-files checkbox")
        # ttk.Checkbutton.cget("variable") returns the Tcl variable NAME (a str), never a
        # BooleanVar, so the box state is read through instate() while the dialog is alive.
        self.assertFalse(shown[0]["selected"],
                         "the delete-files box must start unchecked")
        self.assertEqual(rows.calls["remove"], ["a"])
        self.assertEqual(rows.delete_flags, [False],
                         "the delete-files box must start unchecked")

    def test_delete_key_opens_the_remove_dialog(self):
        rows = self._use_fake_rows(self._view("a", "active"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a",))
        # bind() returns the widget's binding command (bindseq is not a Tkinter method);
        # same idiom as the Control-a test below.
        self.assertTrue(self.window.tree.bind("<Delete>"),
                        "the table has no <Delete> binding")
        shown = self._answer_remove_dialog("remove")
        self.window._on_delete_key()
        self.assertEqual(len(shown), 1, "<Delete> must confirm through the dialog")
        self.assertEqual(rows.calls["remove"], ["a"])
        self.assertEqual(rows.delete_flags, [False])

    def test_context_menu_remove_confirms_and_untracks(self):
        rows = self._use_fake_rows(self._view("a", "active"))
        self.window._sync_rows()
        self.window._menu_row = "a"
        shown = self._answer_remove_dialog("remove")
        self.window._run_menu_action("remove")
        self.assertEqual(len(shown), 1, "the menu Remove skipped the confirm dialog")
        self.assertEqual(rows.calls["remove"], ["a"])
        self.assertEqual(rows.delete_flags, [False])

    def test_context_menu_cancel_runs_no_controller_call(self):
        rows = self._use_fake_rows(self._view("a", "active"))
        self.window._sync_rows()
        self.window._menu_row = "a"
        self._answer_remove_dialog("cancel")
        self.window._run_menu_action("remove")
        self.assertEqual(rows.calls["remove"], [],
                         "a cancelled removal still commanded the controller")

    def test_context_menu_remove_acts_on_the_whole_selection(self):
        # The defect: right-clicking inside a multi-row selection keeps every selected row
        # (_on_right_click only replaces the selection when the clicked row is outside it),
        # but the menu's Remove used to act on _menu_row alone.  It must confirm once for the
        # whole selection, exactly like the toolbar button and <Delete>.
        rows = self._use_fake_rows(
            self._view("a", "active"), self._view("b", "paused"), self._view("c", "complete"))
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ("a", "b", "c"))
        self.window.tree.selection_set(("a", "b", "c"))
        self.window._menu_row = "b"
        # The menu label names the size of the batch it is about to run.
        self.window._configure_menu()
        label = str(self.window._row_menu.entrycget(self.window._menu_indices["remove"],
                                                     "label"))
        self.assertIn("3", label,
                      f"the remove label does not name the 3-row selection: {label!r}")
        shown = self._answer_remove_dialog("remove")
        self.window._run_menu_action("remove")
        self.assertEqual(len(shown), 1, "the menu Remove must ask once for the whole selection")
        self.assertIn("3", shown[0]["text"],
                      f"the confirmation does not name the selection count: {shown[0]['text']!r}")
        self.assertEqual(rows.calls["remove"], ["a", "b", "c"],
                         "the menu Remove ignored the multi-row selection")
        self.assertEqual(rows.delete_flags, [False, False, False])
        # Untouched rows stay untouched.
        self.assertEqual(rows.calls["pause"], [])
        self.assertEqual(rows.calls["resume"], [])

    def test_context_menu_remove_single_selection_removes_only_that_row(self):
        # _on_right_click semantics on a row outside any selection: the selection becomes
        # that one row, and the menu Remove must act on exactly it - one dialog, one call.
        rows = self._use_fake_rows(
            self._view("a", "active"), self._view("b", "paused"), self._view("c", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set("b")
        self.window._menu_row = "b"
        self.window._configure_menu()
        label = str(self.window._row_menu.entrycget(self.window._menu_indices["remove"],
                                                     "label"))
        self.assertEqual(label, TEXT["action_remove"],
                         "a single target must keep the plain Remove label")
        shown = self._answer_remove_dialog("remove")
        self.window._run_menu_action("remove")
        self.assertEqual(len(shown), 1)
        self.assertEqual(rows.calls["remove"], ["b"],
                         "the menu Remove did not act on the single selected row")
        self.assertEqual(rows.delete_flags, [False])

    def test_open_file_menu_action_launches_the_finished_file(self):
        view = self._view("a", "complete")
        path = Path(view.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        self._use_fake_rows(view)
        self.window._sync_rows()
        self.window._menu_row = "a"
        with patch("amdownloader.ui.main_window.os.startfile") as opener:
            self.window._run_menu_action("open_file")
        opener.assert_called_once_with(str(path))

    def test_open_file_menu_action_refused_without_a_file(self):
        self._use_fake_rows(self._view("a", "complete"))  # path never created
        self.window._sync_rows()
        self.window._menu_row = "a"
        with patch("amdownloader.ui.main_window.os.startfile") as opener:
            self.window._run_menu_action("open_file")
        opener.assert_not_called()

    def test_clear_completed_removes_only_finished_rows(self):
        rows = self._use_fake_rows(
            self._view("c1", "complete"), self._view("r", "active"),
            self._view("c2", "complete"), self._view("p", "paused"))
        self.window._sync_rows()
        self.window._clear_completed()
        self.assertEqual(rows.calls["remove"], ["c1", "c2"])
        self.assertEqual(rows.delete_flags, [False, False],
                         "Clear completed must never delete files")

    def test_clear_completed_label_reports_the_count(self):
        self._use_fake_rows(self._view("c1", "complete"), self._view("c2", "complete"),
                            self._view("a", "active"))
        self.window._sync_rows()
        index = self.window._menu_indices["clear_completed"]
        self.window._menu_row = "c1"
        self.window._configure_menu()
        label = str(self.window._row_menu.entrycget(index, "label"))
        self.assertIn("2", label, f"the label does not name the count: {label!r}")
        self.assertNotEqual(str(self.window._row_menu.entrycget(index, "state")),
                            "disabled")
        self.window._menu_row = "a"
        self.window._configure_menu()
        self.assertEqual(str(self.window._row_menu.entrycget(index, "state")),
                         "disabled",
                         "clear_completed must be greyed on a row that is not complete")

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
        self._answer_remove_dialog("remove")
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


    # -- batch paste, duplicates, row context menu --------------------------

    def test_parse_url_block_splits_valid_lines(self):
        text = "https://example.com/a.bin\nnot a url\n\n  https://example.com/b.bin  \n"
        urls, skipped, truncated = parse_url_block(text)
        self.assertEqual(urls, ["https://example.com/a.bin", "https://example.com/b.bin"])
        self.assertEqual([line for line, _reason in skipped], ["not a url"])
        self.assertFalse(truncated)
        many = [f"https://example.com/c{i}.bin" for i in range(205)]
        urls, _skipped, truncated = parse_url_block("\n".join(many))
        self.assertEqual(len(urls), 200)
        self.assertTrue(truncated)

    def test_batch_result_reaches_add_many_once_with_a_summary(self):
        calls = []

        def fake_add_many(urls, **kwargs):
            calls.append((list(urls), kwargs))
            return [AddResult("added", None, urls[0]),
                    AddResult("bad", None, "nope", "URL must use http or https")]

        with patch.object(self.controller, "add_many", side_effect=fake_add_many):
            self.window._apply_add_result({
                "urls": ["https://example.com/a.bin", "nope"],
                "folder": str(self.tmp), "filename": None, "conns": 4})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["https://example.com/a.bin", "nope"])
        self.assertEqual(calls[0][1], {"folder": str(self.tmp), "filename": None, "conns": 4})
        self.assertIn("1 added, 1 skipped", self.window._message)
        self.assertIn("http", self.window._message)

    def test_single_url_result_still_routes_to_add(self):
        with patch.object(self.controller, "add") as add:
            self.window._apply_add_result({
                "url": "https://example.com/one.bin",
                "folder": str(self.tmp), "filename": "one.bin", "conns": 4})
        add.assert_called_once_with(url="https://example.com/one.bin", folder=str(self.tmp),
                                    filename="one.bin", conns=4)

    def test_duplicate_notice_highlights_the_row_and_says_so(self):
        self._use_fake_rows(self._view("dup1", "active"))
        self.window._sync_rows()
        notice = AddResult("duplicate", "dup1", "https://example.com/dup1.bin")
        with patch.object(self.controller, "take_add_results", return_value=[notice]):
            self.window._drain_add_results()
        self.assertIn("dup1", self.window.tree.selection())
        self.assertIn("Already in the list", self.window._message)
        self.assertIn("dup1.bin", self.window._message)

    def test_periodic_tick_surfaces_pending_duplicates(self):
        self._use_fake_rows(self._view("dup2", "queued"))
        notice = AddResult("duplicate", "dup2", "https://example.com/dup2.bin")
        with patch.object(self.controller, "take_add_results", return_value=[notice]):
            self.window._periodic()
        self.assertIn("dup2", self.window.tree.selection())
        self.assertIn("Already in the list", self.window._message)

    def test_menu_state_truth_table(self):
        cases = {
            "queued":   {"start_now": True, "move_up": True, "move_down": True,
                         "retry": False, "show_error": False, "open_file": False,
                         "remove": True, "clear_completed": False},
            "active":   {"start_now": False, "move_up": False, "move_down": False,
                         "retry": False, "show_error": False, "open_file": False,
                         "remove": True, "clear_completed": False},
            "paused":   {"start_now": True, "move_up": False, "move_down": False,
                         "retry": False, "show_error": False, "open_file": False,
                         "remove": True, "clear_completed": False},
            "failed":   {"start_now": False, "move_up": False, "move_down": False,
                         "retry": True, "show_error": False, "open_file": False,
                         "remove": True, "clear_completed": False},
            "canceled": {"start_now": False, "move_up": False, "move_down": False,
                         "retry": True, "show_error": False, "open_file": False,
                         "remove": True, "clear_completed": False},
            "complete": {"start_now": False, "move_up": False, "move_down": False,
                         "retry": False, "show_error": False, "open_file": False,
                         "remove": True, "clear_completed": True},
        }
        self.assertEqual(set(MENU_ACTIONS),
                         {action for per_state in cases.values() for action in per_state})
        for state, expected in cases.items():
            view = self._view("v", state)
            for action, want in expected.items():
                self.assertEqual(_menu_state(action, view), want,
                                 f"{action} on a {state} row")
        for action in MENU_ACTIONS:
            self.assertFalse(_menu_state(action, None), f"{action} with no row")
        with_error = replace(self._view("v", "failed"), error="403 forbidden")
        self.assertTrue(_menu_state("show_error", with_error))
        # open_file needs the finished file to actually exist on disk.
        real = self.tmp / "downloads" / "on-disk.bin"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_bytes(b"x")
        on_disk = replace(self._view("v", "complete"), path=str(real))
        self.assertTrue(_menu_state("open_file", on_disk))
        not_done = replace(on_disk, state="paused")
        self.assertFalse(_menu_state("open_file", not_done),
                         "open_file must not be offered for an unfinished download")

    def test_menu_actions_only_fire_for_the_enabled_states(self):
        self._use_fake_rows(self._view("a", "active"), self._view("q", "queued"))
        self.window._sync_rows()
        commands = []
        with patch.object(self.controller, "start_now",
                          side_effect=lambda i: commands.append(("start", i))), \
                patch.object(self.controller, "move",
                             side_effect=lambda i, d: commands.append(("move", i, d))):
            self.window._menu_row = "q"
            self.window._run_menu_action("start_now")
            self.window._run_menu_action("move_up")
            self.window._run_menu_action("move_down")
            # The active row is a disabled target: nothing may be commanded for it.
            self.window._menu_row = "a"
            self.window._run_menu_action("start_now")
            self.window._run_menu_action("move_up")
        self.assertEqual(commands, [("start", "q"), ("move", "q", -1), ("move", "q", 1)])

    def test_show_row_error_surfaces_the_failure_reason(self):
        self._use_fake_rows(self._view("f", "failed"))
        self.window._sync_rows()
        self.window._views["f"] = replace(self.window._views["f"], error="proxy refused")
        self.window._menu_row = "f"
        self.window._run_menu_action("show_error")
        self.assertIn("proxy refused", self.window._message)
        self.assertEqual(self.window._detail_vars["error"].get(), "proxy refused")
        self.assertIn("f", self.window.tree.selection())

    def test_show_row_error_without_a_message_states_so(self):
        self._use_fake_rows(self._view("f", "failed"))
        self.window._sync_rows()
        # _run_menu_action refuses show_error on a row with no stored error (the item is
        # greyed), so the no-message fallback is exercised on the direct call path.
        self.window._show_row_error("f")
        self.assertIn("No error recorded", self.window._message)

    # -- v0.6.1: segment progress, start-at label, start_at routing -----------

    def test_segment_counts_show_in_row_and_details(self):
        self._use_fake_rows(self._view("s", "active", size=0))
        self.window._live["s"] = Progress(download_id="s", downloaded=120, total=None,
                                          speed=1024, active_workers=1,
                                          segments_done=12, segments_total=48)
        self.window._sync_rows()
        values = self.window.tree.item("s", "values")
        self.assertIn("12/48 segments", str(values[2]), values)
        self.window.tree.selection_set(("s",))
        self.window._update_details()
        self.assertIn("12/48 segments", self.window._detail_vars["progress"].get())

    def test_no_segment_text_without_counts(self):
        self._use_fake_rows(self._view("p", "active", size=0))
        self.window._live["p"] = Progress(download_id="p", downloaded=120, total=None,
                                          speed=1024, active_workers=1)
        self.window._sync_rows()
        values = self.window.tree.item("p", "values")
        self.assertNotIn("segments", str(values[2]), values)
        self.window.tree.selection_set(("p",))
        self.window._update_details()
        self.assertNotIn("segments", self.window._detail_vars["progress"].get())

    def test_queued_row_with_a_future_start_shows_the_starts_label(self):
        future = time.time() + 2 * 3600
        self._use_fake_rows(replace(self._view("z", "queued"), not_before=future))
        self.window._sync_rows()
        values = self.window.tree.item("z", "values")
        expected = TEXT["queued_starts_at"].format(time=time.strftime(
            "%H:%M" if time.localtime(future)[:3] == time.localtime()[:3]
            else "%Y-%m-%d %H:%M", time.localtime(future)))
        self.assertEqual(str(values[6]), expected, values)
        self.window.tree.selection_set(("z",))
        self.window._update_details()
        self.assertEqual(self.window._detail_vars["state"].get(), expected)

    def test_queued_row_with_a_passed_start_just_says_queued(self):
        self._use_fake_rows(replace(self._view("d", "queued"),
                                    not_before=time.time() - 60))
        self.window._sync_rows()
        values = self.window.tree.item("d", "values")
        self.assertNotIn("starts", str(values[6]), values)
        self.assertEqual(str(values[6]).lower(), "queued")

    def test_start_at_reaches_add_and_add_many(self):
        future = time.time() + 600
        with patch.object(self.controller, "add") as add:
            self.window._apply_add_result({
                "url": "https://example.com/late.bin", "folder": str(self.tmp),
                "filename": None, "conns": 4, "start_at": future})
        add.assert_called_once_with(url="https://example.com/late.bin",
                                    folder=str(self.tmp), filename=None, conns=4,
                                    start_at=future)
        with patch.object(self.controller, "add_many", return_value=[]) as add_many:
            self.window._apply_add_result({
                "urls": ["https://example.com/b1.bin"], "folder": str(self.tmp),
                "filename": None, "conns": 4, "start_at": future})
        add_many.assert_called_once_with(
            ["https://example.com/b1.bin"], folder=str(self.tmp),
            filename=None, conns=4, start_at=future)


    # -- checksum feature: add dialog + details pane + copy SHA-256 ----------

    def _close_dialog(self, dialog):
        """Best-effort teardown for a modal AddDialog left open by a test."""
        try:
            if dialog.window.winfo_exists():
                try:
                    dialog.window.grab_release()
                except tk.TclError:
                    pass
                dialog.window.destroy()
        except tk.TclError:
            pass

    def test_add_dialog_normalises_expected_sha256(self):
        """A sha256sum-style line is reduced to a bare 64-char lowercase hex digest."""
        digest = "a" * 63 + "b"
        dialog = AddDialog(self.root, default_folder=str(self.tmp), max_conns=6)
        self.addCleanup(self._close_dialog, dialog)
        dialog._url_var.set("https://example.com/file.bin")
        dialog._folder_var.set(str(self.tmp))
        dialog._sha_var.set(f"{digest}  file.bin")  # text-mode sha256sum line
        dialog._on_ok()
        self.assertIsNotNone(dialog.result)
        self.assertIn("expected_sha256", dialog.result)
        stored = dialog.result["expected_sha256"]
        self.assertEqual(stored, digest)
        self.assertEqual(stored, normalise_digest(f"{digest}  file.bin"))
        self.assertRegex(stored, r"^[0-9a-f]{64}$")
        self.assertFalse(dialog.window.winfo_exists(), "OK must close the dialog")

    def test_add_dialog_blocks_ok_on_malformed_expected_sha256(self):
        """A bad checksum keeps the dialog open, leaves result None, shows the inline error."""
        dialog = AddDialog(self.root, default_folder=str(self.tmp), max_conns=6)
        self.addCleanup(self._close_dialog, dialog)
        dialog._url_var.set("https://example.com/file.bin")
        dialog._folder_var.set(str(self.tmp))
        dialog._sha_var.set("zzz-not-a-valid-checksum")
        dialog._on_ok()
        self.assertIsNone(dialog.result, "a malformed digest must not produce a result")
        self.assertTrue(dialog.window.winfo_exists(),
                        "the dialog must stay open when the checksum is rejected")
        self.assertEqual(dialog._error_var.get(), TEXT["add_expected_bad"])

    def test_add_dialog_blank_expected_sha256_stores_none(self):
        """Blank means no verification: the code stores None (not an empty string)."""
        dialog = AddDialog(self.root, default_folder=str(self.tmp), max_conns=6)
        self.addCleanup(self._close_dialog, dialog)
        dialog._url_var.set("https://example.com/file.bin")
        dialog._folder_var.set(str(self.tmp))
        dialog._sha_var.set("")
        dialog._on_ok()
        self.assertIsNotNone(dialog.result)
        self.assertIn("expected_sha256", dialog.result)
        self.assertIsNone(dialog.result["expected_sha256"])

    def test_details_pane_shows_truncated_expected_sha256(self):
        """A complete row with an expected digest shows presenters.digest_text of it."""
        digest = "f" * 64
        view = replace(self._view("d", "complete"), expected_sha256=digest)
        self._use_fake_rows(view)
        self.window._sync_rows()
        self.window.tree.selection_set(("d",))
        self.window._update_details()
        shown = self.window._detail_vars["sha256"].get()
        self.assertEqual(shown, presenters.digest_text(digest))
        self.assertEqual(shown, "f" * 12 + "…")

    def test_details_pane_shows_placeholder_without_expected_sha256(self):
        """No expected digest on the record: the row reads the not-available placeholder."""
        self._use_fake_rows(self._view("d", "complete"))  # expected_sha256 defaults to None
        self.window._sync_rows()
        self.window.tree.selection_set(("d",))
        self.window._update_details()
        self.assertEqual(self.window._detail_vars["sha256"].get(), TEXT["not_available"])

    def test_copy_sha_button_enabled_only_for_complete_rows(self):
        """Copy SHA-256 stays disabled for an in-flight row and arms once complete."""
        self._use_fake_rows(self._view("a", "active"), self._view("d", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set(("a",))
        self.window._update_details()
        self.assertIn("disabled", self.window._sha_copy_button.state(),
                      "Copy SHA-256 must be disabled before the file is complete")
        self.window.tree.selection_set(("d",))
        self.window._update_details()
        self.assertNotIn("disabled", self.window._sha_copy_button.state(),
                         "Copy SHA-256 must be enabled for a finished download")

    def test_copy_sha256_hashes_off_thread_and_copies_to_clipboard(self):
        """The button hashes off the Tk thread; the result lands on the clipboard on it."""
        digest = "c" * 64
        self._use_fake_rows(self._view("d", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set(("d",))
        self.window._update_details()
        with patch("amdownloader.ui.main_window.sha256_file", return_value=digest) as hasher:
            self.window._copy_sha256()
            self.assertTrue(self.window._sha_copy_busy,
                            "the copy path must mark itself busy while hashing")
            self.assertIn("disabled", self.window._sha_copy_button.state(),
                          "the button must stay disabled while a computation is in flight")
            self.assertIsNotNone(self.window._sha_poll_id,
                                 "starting the copy must arm the poll timer")
            self.assertTrue(self._wait_for(lambda: not self.window._sha_copy_busy, seconds=5.0),
                            "the SHA-256 result never reached the Tk thread")
        hasher.assert_called_once()
        self.assertEqual(self.window.root.clipboard_get(), digest)
        self.assertIn(presenters.digest_text(digest), self.window._message)
        self.assertNotIn("disabled", self.window._sha_copy_button.state(),
                         "the button was not re-armed after a successful copy")

    def test_close_cancels_pending_sha_poll(self):
        """close() after_cancel()s a live SHA poll so it can never fire on a dead widget."""
        digest = "d" * 64
        self._use_fake_rows(self._view("d", "complete"))
        self.window._sync_rows()
        self.window.tree.selection_set(("d",))
        self.window._update_details()
        cancelled = []
        original_cancel = self.window.root.after_cancel

        def recording_cancel(callback_id):
            cancelled.append(callback_id)
            return original_cancel(callback_id)

        with patch("amdownloader.ui.main_window.sha256_file", return_value=digest):
            self.window._copy_sha256()
            poll_id = self.window._sha_poll_id
            self.assertIsNotNone(poll_id, "no poll timer armed to cancel on close")
            # No root.update() here: the poll must still be pending when close() runs.
            with patch.object(self.window.root, "after_cancel", side_effect=recording_cancel):
                self.window.close()
        self.assertIsNone(self.window._sha_poll_id, "close must clear the stored poll id")
        self.assertIn(poll_id, cancelled,
                      "close did not after_cancel the SHA-256 poll timer")

    # -- v0.6.2: click-to-sort, text filter, stored geometry ------------------

    def test_heading_click_sorts_by_size_ascending_then_descending(self):
        """One heading click sorts the visible rows ascending; the second click reverses."""
        self._use_fake_rows(
            self._view("a", "queued", size=3 * 1024 * 1024),
            self._view("b", "queued", size=1 * 1024 * 1024),
            self._view("c", "queued", size=2 * 1024 * 1024),
        )
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ("a", "b", "c"),
                         "without a sort the controller order must be kept")
        self.window._on_sort("size")
        self.assertEqual(self.window.tree.get_children(), ("b", "c", "a"),
                         "the first size click must sort ascending by byte count")
        self.window._on_sort("size")
        self.assertEqual(self.window.tree.get_children(), ("a", "c", "b"),
                         "the second click on the same column must reverse the order")

    def test_sorting_keeps_the_selected_row_selected(self):
        """A sort that moves a row must not silently drop the selection or the details pane."""
        self._use_fake_rows(
            self._view("a", "queued", size=3 * 1024 * 1024),
            self._view("b", "queued", size=2 * 1024 * 1024),
            self._view("c", "queued", size=1 * 1024 * 1024),
        )
        self.window._sync_rows()
        self.window.tree.selection_set(("b",))
        self.window._on_sort("size")
        self.assertEqual(self.window.tree.get_children(), ("c", "b", "a"),
                         "the sort did not actually reorder the rows")
        self.assertEqual(set(self.window.tree.selection()), {"b"},
                         "a sort dropped the selection")
        self.window._update_details()
        self.assertEqual(self.window._detail_vars["file"].get(), "b.bin",
                         "the details pane lost the row that survived the sort")

    def test_only_one_heading_carries_the_sort_arrow(self):
        """Exactly one heading shows an arrow, it follows the active column, and it never stacks."""
        columns = [name for name, _key, _width, _stretch in COLUMNS]
        self.window._on_sort("name")
        texts = {name: str(self.window.tree.heading(name)["text"]) for name in columns}
        self.assertEqual([n for n in columns if texts[n].endswith("▲")], ["name"],
                         f"expected exactly one ascending arrow: {texts}")
        self.assertEqual([n for n in columns if texts[n].endswith("▼")], [])
        self.assertEqual(texts["name"], TEXT["column_name"] + " ▲",
                         "the arrow must be appended to the untouched base heading text")
        self.window._on_sort("name")
        texts = {name: str(self.window.tree.heading(name)["text"]) for name in columns}
        self.assertEqual([n for n in columns if texts[n].endswith("▲")], [],
                         "an ascending arrow survived the direction toggle")
        self.assertEqual([n for n in columns if texts[n].endswith("▼")], ["name"],
                         f"expected exactly one descending arrow: {texts}")
        self.assertEqual(texts["name"], TEXT["column_name"] + " ▼")

    def test_filter_entry_hides_rows_and_clearing_restores_them(self):
        """The entry's StringVar + handler filter the snapshot; Clear brings every row back."""
        rows = self._use_fake_rows(
            self._view("alpha", "queued"), self._view("beta", "queued"))
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ("alpha", "beta"))
        # The real wiring: the entry binds <KeyRelease> to the handler, and the handler reads
        # the entry's own tk.StringVar (main_window._build_table names it _filter_text).
        self.assertTrue(self.window.filter_entry.bind("<KeyRelease>"),
                        "the filter entry has no <KeyRelease> binding")
        self.window._filter_text.set("beta")
        self.window._on_filter_change()
        self.assertEqual(self.window.tree.get_children(), ("beta",))
        self.assertEqual(rows.list_calls, 1,
                         "typing in the filter re-read the controller snapshot")
        self.window._on_filter_clear()
        self.assertEqual(self.window.tree.get_children(), ("alpha", "beta"))
        self.assertEqual(self.window._filter_text.get(), "")

    def test_filter_with_no_match_shows_the_empty_state_line(self):
        """The no-match line is grid-shown only for a non-blank filter over zero visible rows.

        The suite runs on a withdrawn root, where winfo_ismapped() is 0 for EVERY child, so
        the observable is grid_info(): non-empty while the label is grid-managed, {} after
        grid_remove() (verified against this Tk build before writing the test).
        """
        rows = self._use_fake_rows(self._view("only", "queued"))
        self.window._sync_rows()
        self.assertEqual(self.window._empty_label.grid_info(), {},
                         "the empty-state line is managed before any filter is typed")
        self.window._filter_text.set("nothing-matches-this")
        self.window._on_filter_change()
        self.root.update()
        self.assertEqual(self.window.tree.get_children(), ())
        self.assertTrue(self.window._empty_label.grid_info(),
                        "a filter matching nothing did not show the no-match line")
        self.assertEqual(str(self.window._empty_label.cget("text")), TEXT["filter_no_match"])
        self.window._on_filter_clear()
        self.root.update()
        self.assertEqual(self.window._empty_label.grid_info(), {},
                         "clearing the filter left the no-match line on screen")
        # An empty table with a blank filter is the normal idle state, never a "no match".
        rows.views = []
        self.window._sync_rows()
        self.assertEqual(self.window.tree.get_children(), ())
        self.window._filter_text.set("")
        self.window._on_filter_change()
        self.root.update()
        self.assertEqual(self.window._empty_label.grid_info(), {},
                         "a blank filter over zero rows showed the no-match line")

    def test_apply_geometry_restores_stored_size_and_rejects_too_small(self):
        """A stored geometry at/above the minimums is applied verbatim; 400x300 is not.

        Observable chosen: the string passed to ``root.geometry`` (recorded by the patch
        below).  A withdrawn root never honours a geometry request, so winfo_geometry()
        still reads "55x19+0+0" after root.geometry("1100x700+10+10") - measured on this
        Tk build - and could not carry the assertion.

        The below-minimum fallback now carries an explicit non-negative position (centred on
        the primary screen), not just a size, so the window can never land off-screen: this
        asserts the size minimums AND that the fallback is a ``WIDTHxHEIGHT+LEFT+TOP`` with a
        reachable (>=0) top-left.
        """
        applied = []
        with patch.object(self.root, "geometry", applied.append):
            self.window.settings = replace(self.settings, window_geometry="1100x700+10+10")
            self.window._apply_geometry()
            self.assertEqual(applied, ["1100x700+10+10"],
                             "_apply_geometry ignored a valid stored geometry")
            self.window.settings = replace(self.settings, window_geometry="400x300")
            self.window._apply_geometry()
        self.assertEqual(len(applied), 2, "the below-minimum case did not apply a fallback")
        fallback = applied[1]
        self.assertNotEqual(fallback, "400x300", "a below-minimum stored size was applied")
        match = re.fullmatch(r"(\d{1,4})x(\d{1,4})\+(\d+)\+(\d+)", fallback)
        self.assertIsNotNone(match, f"unexpected fallback geometry: {fallback!r}")
        self.assertGreaterEqual(int(match.group(1)), MIN_WIDTH, fallback)
        self.assertGreaterEqual(int(match.group(2)), MIN_HEIGHT, fallback)
        self.assertGreaterEqual(int(match.group(3)), 0, fallback)
        self.assertGreaterEqual(int(match.group(4)), 0, fallback)

    # -- _save_geometry: only persist a window the user would want back ----------

    def test_save_geometry_skipped_when_window_iconic(self):
        """A minimised window reports 1x1+0+0, so nothing may be written from that state.

        This is the shipped-release bug: shutdown reached from ``close_to_tray`` (or the
        auto-update restart) iconified the root first, and the old save path wrote whatever
        ``winfo_geometry`` returned. With ``root.state()`` stubbed to "iconic", the recorded
        ``save_settings`` calls must stay empty even though a good-looking size is reported.
        """
        with patch.object(self.window.root, "state", return_value="iconic"), \
                patch.object(self.window.root, "winfo_geometry",
                             return_value="1100x700+10+10"):
            self.window._save_geometry()
        self.assertEqual(self.save_settings_calls, [],
                         "geometry was saved while the window was iconified")

    def test_save_geometry_writes_when_window_normal(self):
        """A normal window at a usable size is remembered verbatim."""
        with patch.object(self.window.root, "state", return_value="normal"), \
                patch.object(self.window.root, "winfo_geometry",
                             return_value="1100x700+10+10"):
            self.window._save_geometry()
        self.assertEqual(len(self.save_settings_calls), 1,
                         "a usable normal geometry was not saved")
        self.assertEqual(self.save_settings_calls[-1].window_geometry, "1100x700+10+10")

    def test_save_geometry_refuses_degenerate_size_even_when_normal(self):
        """A below-minimum size (the poisoned 1x1+0+0) is refused even in the normal state."""
        with patch.object(self.window.root, "state", return_value="normal"), \
                patch.object(self.window.root, "winfo_geometry",
                             return_value="1x1+0+0"):
            self.window._save_geometry()
        self.assertEqual(self.save_settings_calls, [],
                         "a degenerate 1x1 geometry was persisted from the normal state")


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
