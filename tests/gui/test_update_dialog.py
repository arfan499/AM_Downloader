"""The update dialog must never freeze Tk and never show a raw exception as the headline.

These drive the real widget: the constructor kicks a check on a worker thread, ``install()``
runs :func:`amdownloader.app.update.prepare` off the Tk thread and
:func:`amdownloader.app.update.launch_swap` on it, progress and failure are marshalled back
through ``window.after``. ``update.check`` / ``update.prepare`` / ``update.launch_swap`` are
patched so no network is touched and the thread identities are observable.
"""

from __future__ import annotations

import gc
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from amdownloader.app import update as update_mod
from amdownloader.ui import update_dialog as dialog_mod
from amdownloader.ui.strings import TEXT
from amdownloader.ui.update_dialog import UpdateDialog, headline_for


def newer_release():
    return update_mod.Release(version="99.0.0", page_url="https://example.com/releases",
                              portable_url=None, setup_url="https://example.com/setup.zip")


class HeadlineTests(unittest.TestCase):
    def test_every_phase_maps_to_a_human_sentence(self):
        cases = {
            "connect": "update_failed_connect",
            "transfer": "update_failed_transfer",
            "size": "update_failed_size",
            "http": "update_failed_http",
            "cancelled": "update_canceled",
        }
        for phase, key in cases.items():
            exc = update_mod.UpdateDownloadError("boom", phase=phase)
            self.assertEqual(headline_for(exc), TEXT[key], phase)

    def test_unknown_exception_maps_to_generic(self):
        self.assertEqual(headline_for(RuntimeError("weird")), TEXT["update_failed_generic"])
        plain = update_mod.UpdateTransferError("x")
        plain.phase = "nonsense"
        self.assertEqual(headline_for(plain), TEXT["update_failed_generic"])


class UpdateDialogTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.main_ident = threading.get_ident()
        # Profile guard, mirroring tests/gui/test_main_window.py: a successful install reaches
        # ui/update_dialog.py's update.note_pending_update(version), which writes the real
        # %LOCALAPPDATA%\AMDownloader\update-pending.json, and the swap helper would append
        # update.log beside it. Redirect both paths into a temp dir and record note_pending_update
        # instead of writing. consume_pending_update stays real (no test here asserts on it).
        # Registered before _teardown so cleanups run LIFO: dialogs close and workers finish
        # first, then the patches stop, then the temp dir goes.
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.pending_marker = Path(self._temp.name) / "update-pending.json"
        self.update_log = Path(self._temp.name) / "update.log"
        marker = patch.object(update_mod, "pending_update_path",
                              return_value=self.pending_marker)
        marker.start()
        self.addCleanup(marker.stop)
        log = patch.object(update_mod, "update_log_path", return_value=self.update_log)
        log.start()
        self.addCleanup(log.stop)
        self.pending_notes: list[str] = []
        notes = patch.object(update_mod, "note_pending_update",
                             side_effect=self.pending_notes.append)
        notes.start()
        self.addCleanup(notes.stop)
        self.addCleanup(self._teardown)
        self._dialogs: list[UpdateDialog] = []

    def _teardown(self):
        for dialog in self._dialogs:
            try:
                if dialog.window.winfo_exists():
                    dialog._close()
            except tk.TclError:
                pass
        # Drain any after()-scheduled work (progress-bar animation included) before destroy.
        self._drain()
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        gc.collect()

    def _drain(self, seconds=2.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.root.update()
            try:
                pending = self.root.tk.splitlist(self.root.tk.call("after", "info"))
            except tk.TclError:
                break
            if not pending:
                break
            time.sleep(0.01)

    def _wait_for(self, predicate, seconds=5.0):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def _open(self, *, check=None, expect_release=True):
        patcher = patch.object(update_mod, "check", check or (lambda **kw: newer_release()))
        patcher.start()
        self.addCleanup(patcher.stop)
        dialog = UpdateDialog(self.root, on_install=lambda: None)
        self._dialogs.append(dialog)
        # Wait for the check worker's result to be marshalled back and painted on the Tk thread.
        # When a release is expected, it must have landed in dialog._release; when none is
        # expected (offline path) the correct product behaviour is a null release, so the settled
        # signal is the busy flag clearing. Either way the assertion below proves the dialog
        # actually finished the check on the Tk thread rather than the test racing it.
        if expect_release:
            settled = lambda: dialog._release is not None and not dialog._busy
        else:
            settled = lambda: not dialog._busy and dialog._release is None
        self.assertTrue(self._wait_for(settled), "the check never completed on the Tk thread")
        return dialog

    def test_install_download_runs_off_the_tk_thread(self):
        prepared_idents: list[int] = []
        swapped_idents: list[int] = []
        installed = []
        handoff = (False, Path("C:/tmp/setup.zip"), Path("C:/app/app.exe"))

        def fake_prepare(release, **kwargs):
            prepared_idents.append(threading.get_ident())
            # drive a progress callback from the worker thread, as the real download does
            progress = kwargs.get("progress")
            if progress:
                progress(1024, 2048)
            return handoff

        def fake_launch_swap(portable, downloaded, target):
            swapped_idents.append(threading.get_ident())
            return "C:/tmp/swap.ps1"

        dialog = self._open()
        dialog._on_install = lambda: installed.append(True)
        with patch.object(update_mod, "prepare", fake_prepare), \
                patch.object(update_mod, "launch_swap", fake_launch_swap), \
                patch.object(dialog_mod.messagebox, "askyesno", return_value=True):
            dialog.install()
            self.assertTrue(self._wait_for(lambda: bool(installed)),
                            "install did not complete and call on_install")

        self.assertTrue(installed, "install did not call on_install")
        # The transfer ran on a worker thread; the swap and the on_install hand-off ran on Tk.
        self.assertNotEqual(prepared_idents[0], self.main_ident)
        self.assertEqual(swapped_idents, [self.main_ident])
        self.assertEqual(installed, [True])

    def test_failure_shows_a_human_headline_not_the_raw_exception(self):
        raw = "direct: [WinError 10060] A connection attempt failed ... urlopen error"

        def boom(release, **kwargs):
            raise update_mod.UpdateConnectError(raw)

        dialog = self._open()
        with patch.object(update_mod, "prepare", boom), \
                patch.object(dialog_mod.messagebox, "askyesno", return_value=True):
            dialog.install()
            self.assertTrue(self._wait_for(lambda: dialog._failure is not None),
                            "the failure was never surfaced on the Tk thread")

        status = dialog._status.get()
        self.assertIn(TEXT["update_failed_connect"], status)
        self.assertIn(TEXT["update_failed_hint"], status)
        # The raw wire text must never be the headline.
        self.assertNotIn("WinError", status)
        self.assertNotIn("urlopen", status)
        # It is retained for a details/expandable path, not shown in the headline.
        self.assertEqual(str(dialog._failure), raw)
        # The user is not stuck: manual + retry are re-enabled and the window stays open.
        self.assertTrue(dialog.window.winfo_exists())
        self.assertNotIn("disabled", dialog._manual_button.state())
        self.assertNotIn("disabled", dialog._install_button.state())
        self.assertNotIn("disabled", dialog._check_button.state())

    def test_non_network_failure_still_surfaces(self):
        # An unwritable folder / swap failure has no phase -> generic headline, no crash.
        dialog = self._open()
        installed = []
        dialog._on_install = lambda: installed.append(True)
        with patch.object(update_mod, "prepare",
                          lambda release, **kw: (False, Path("x"), Path("y"))), \
                patch.object(update_mod, "launch_swap",
                             side_effect=OSError("cannot spawn powershell")), \
                patch.object(dialog_mod.messagebox, "askyesno", return_value=True):
            dialog.install()
            self.assertTrue(self._wait_for(lambda: dialog._failure is not None))
        self.assertIn(TEXT["update_failed_generic"], dialog._status.get())
        self.assertEqual(installed, [])
        self.assertTrue(dialog.window.winfo_exists())

    def test_cancel_reports_cancelled_and_never_installs(self):
        started = threading.Event()

        def blocking_prepare(release, **kwargs):
            started.set()
            cancel = kwargs.get("cancel")
            cancel.wait(5.0)
            raise update_mod.UpdateCancelled("cancelled")

        dialog = self._open()
        installed = []
        dialog._on_install = lambda: installed.append(True)
        with patch.object(update_mod, "prepare", blocking_prepare), \
                patch.object(dialog_mod.messagebox, "askyesno", return_value=True):
            dialog.install()
            self.assertTrue(started.wait(5.0), "the install worker never started")
            # Cancel runs on the Tk thread; it must set the shared event the worker waits on.
            dialog._request_cancel()
            self.assertTrue(self._wait_for(lambda: dialog._failure is not None))

        self.assertEqual(dialog._status.get(), TEXT["update_canceled"])
        self.assertEqual(installed, [])
        self.assertTrue(dialog._cancel.is_set())
        self.assertTrue(dialog.window.winfo_exists())

    def test_manual_button_opens_the_release_page(self):
        dialog = self._open()
        with patch.object(dialog_mod.webbrowser, "open") as open_page:
            dialog._manual_button.invoke()
        open_page.assert_called_once_with("https://example.com/releases")

    def test_no_update_available_disables_install(self):
        same = update_mod.Release(version=update_mod.__version__, page_url="https://x",
                                  portable_url=None, setup_url="https://x/setup.zip")
        dialog = self._open(check=lambda **kw: same, expect_release=True)
        # The dialog formats the "up to date" template with the app's own version (it imports
        # __version__ from the amdownloader package, the same string update_mod re-exports), so
        # assert the fully rendered text, not the "{version}" template.
        self.assertIn(TEXT["update_latest"].format(version=update_mod.__version__),
                      dialog._status.get())
        self.assertIn("disabled", dialog._install_button.state())
        self.assertIn("disabled", dialog._manual_button.state())

    def test_offline_check_reports_offline_without_crashing(self):
        dialog = self._open(check=lambda **kw: None, expect_release=False)
        # Settled on the Tk thread and reported offline: not merely "not busy", but the exact
        # offline string in the status, with the install button left disabled.
        self.assertIn(TEXT["update_offline"], dialog._status.get())
        self.assertIsNone(dialog._release)
        self.assertIn("disabled", dialog._install_button.state())


    def test_proxy_pair_reaches_check_and_prepare_and_never_a_label(self):
        """Both update paths dial through the configured proxy, password included, and the
        secret must never surface anywhere on the dialog itself."""
        secret = "hunter2-s3cret"
        seen_check: dict = {}
        seen_prepare: dict = {}

        def fake_check(**kwargs):
            seen_check.update(kwargs)
            return newer_release()

        def fake_prepare(release, **kwargs):
            seen_prepare.update(kwargs)
            raise update_mod.UpdateConnectError("no route to the release CDN")

        patcher = patch.object(update_mod, "check", fake_check)
        patcher.start()
        self.addCleanup(patcher.stop)
        dialog = UpdateDialog(self.root, on_install=lambda: None,
                              proxy_setting="http://127.0.0.1:7897",
                              proxy_password=secret)
        self._dialogs.append(dialog)
        self.assertTrue(self._wait_for(lambda: dialog._release is not None and not dialog._busy),
                        "the startup check never completed on the Tk thread")
        self.assertEqual(seen_check["proxy_setting"], "http://127.0.0.1:7897",
                         "the update check dropped the proxy setting")
        self.assertEqual(seen_check["proxy_password"], secret,
                         "the update check dropped the proxy password")

        with patch.object(update_mod, "prepare", fake_prepare), \
                patch.object(dialog_mod.messagebox, "askyesno", return_value=True):
            dialog.install()
            self.assertTrue(self._wait_for(lambda: dialog._failure is not None),
                            "the install failure never surfaced on the Tk thread")
        self.assertEqual(seen_prepare["proxy_setting"], "http://127.0.0.1:7897",
                         "update.prepare dropped the proxy setting")
        self.assertEqual(seen_prepare["proxy_password"], secret,
                         "update.prepare dropped the proxy password")

        # Sweep every string the dialog can show: status line, title, and all widget texts.
        shown = [dialog._status.get(), dialog.window.title()]
        stack = [dialog.window]
        while stack:
            widget = stack.pop()
            try:
                shown.append(str(widget.cget("text")))
                var = widget.cget("textvariable")
                if var:
                    shown.append(str(widget.tk.getvar(var)))
            except (tk.TclError, ValueError):
                pass
            stack.extend(widget.winfo_children())
        joined = " | ".join(shown)
        self.assertNotIn(secret, joined, "the proxy password leaked into a visible string")


if __name__ == "__main__":
    unittest.main()
