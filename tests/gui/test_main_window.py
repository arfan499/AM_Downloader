import socket
import threading
import time
import tkinter as tk
import unittest
import gc
from unittest.mock import patch
from pathlib import Path
from tests.support import ServerTestCase
from amdownloader.app import update as update_mod
from amdownloader.app.controller import DownloadController, DownloadView
from amdownloader.app.events import EventBus, Progress
from amdownloader.app.settings import Settings
from amdownloader.ui.main_window import MainWindow
from amdownloader.ui.main_window import _ApiAddCallback
from amdownloader.ui.settings_dialog import SettingsDialog
from amdownloader.ui.strings import TEXT

def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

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
        update_mod.check = lambda timeout=10.0: None
        self.addCleanup(setattr, update_mod, "check", self._orig_check)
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

        def check(timeout=10.0):
            worker_ident.append(threading.get_ident())
            finished.set()
            return Release()

        update_mod.check = check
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


if __name__ == "__main__":
    unittest.main()
