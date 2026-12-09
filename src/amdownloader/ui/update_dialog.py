"""Update window: check, then download and install on a worker thread.

The check and the transfer both run off the Tk main thread so the window never freezes: the
download can take a while and, on a machine where the direct route to the release CDN is
blocked, it may retry and fail over to a proxy. Progress is reported through a bar, the
transfer is cancellable, and a failure shows a short human sentence with a "Download
manually" button rather than a raw exception.
"""

from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from amdownloader import __version__
from amdownloader.app import update
from amdownloader.ui.presenters import format_size
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import style_window

#: download-failure phase -> a short human headline.
_HEADLINES = {
    "connect": "update_failed_connect",
    "transfer": "update_failed_transfer",
    "size": "update_failed_size",
    "http": "update_failed_http",
    "cancelled": "update_canceled",
}


def headline_for(exc: BaseException) -> str:
    """The human sentence for a failure, chosen by :attr:`update.UpdateDownloadError.phase`."""
    phase = getattr(exc, "phase", None)
    return TEXT[_HEADLINES.get(phase, "update_failed_generic")]


class UpdateDialog:
    """Modal window; performs the check and the download on worker threads."""

    def __init__(self, parent: tk.Misc, on_install, proxy_setting: str = "",
                 proxy_password: str = "") -> None:
        self._on_install = on_install
        self._proxy_setting = proxy_setting
        # Read once, on the Tk thread: the worker threads below must never reach into the
        # dialog's settings object while they run.
        self._proxy_password = proxy_password
        self._release: update.Release | None = None
        self._busy = False
        self._cancel = threading.Event()
        self._handoff: tuple[bool, update.Path, update.Path] | None = None
        self._failure: BaseException | None = None
        self._last_paint = 0.0
        # Worker -> Tk hand-off. The download thread may only enqueue here: calling
        # ``widget.after`` from a non-main thread raises "main thread is not in main loop".
        # A self-rescheduling poll on the Tk thread drains the queue (the same pattern
        # MainWindow uses for its startup update check).
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._poll_id = None
        self._dismissed = False

        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["update_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._close)
        self.window.columnconfigure(0, weight=1)

        ttk.Label(self.window, text=TEXT["update_current"].format(version=__version__)).grid(
            row=0, column=0, sticky="w", padx=16, pady=(16, 4))
        self._status = tk.StringVar(value=TEXT["update_checking"])
        ttk.Label(self.window, textvariable=self._status, wraplength=440).grid(
            row=1, column=0, sticky="w", padx=16, pady=(0, 6))

        self._progress = ttk.Progressbar(self.window, mode="determinate", length=400)
        self._progress.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 8))
        self._progress.grid_remove()

        buttons = ttk.Frame(self.window)
        buttons.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 14))
        buttons.columnconfigure(0, weight=1)
        self._check_button = ttk.Button(buttons, text=TEXT["update_check"], command=self.check)
        self._check_button.grid(row=0, column=1, padx=(0, 6))
        self._install_button = ttk.Button(buttons, text=TEXT["update_install"],
                                          command=self.install, state="disabled")
        self._install_button.grid(row=0, column=2, padx=(0, 6))
        self._manual_button = ttk.Button(buttons, text=TEXT["update_manual"],
                                         command=self.open_page, state="disabled")
        self._manual_button.grid(row=0, column=3, padx=(0, 6))
        self._cancel_button = ttk.Button(buttons, text=TEXT["update_cancel"],
                                         command=self._request_cancel, state="disabled")
        self._cancel_button.grid(row=0, column=4)

        self.window.grab_set()
        self._schedule_poll()
        self.check()

    # -- worker/Tk hand-off ------------------------------------------------

    def _schedule_poll(self) -> None:
        if self._dismissed:
            return
        try:
            self._poll_id = self.window.after(15, self._poll)
        except tk.TclError:  # pragma: no cover - window destroyed mid-schedule
            self._poll_id = None

    def _poll(self) -> None:
        self._poll_id = None
        if self._dismissed:
            return
        # Run everything the worker queued since the last tick on the Tk thread, oldest first.
        ran = 0
        while ran < 64:
            try:
                action = self._q.get_nowait()
            except queue.Empty:
                break
            ran += 1
            try:
                action()
            except Exception:  # pragma: no cover - a paint must never kill the loop
                pass
        self._schedule_poll()

    # -- actions -----------------------------------------------------------

    def check(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._status.set(TEXT["update_checking"])
        self._install_button.state(["disabled"])
        self._manual_button.state(["disabled"])
        threading.Thread(target=self._check_worker, name="amdl-update-check",
                         daemon=True).start()

    def _check_worker(self) -> None:
        result = update.check(proxy_setting=self._proxy_setting,
                              proxy_password=self._proxy_password)
        self._post(lambda: self._checked(result))

    def _checked(self, release: update.Release | None) -> None:
        self._busy = False
        if not release:
            self._status.set(TEXT["update_offline"])
            return
        self._release = release
        if release.is_newer:
            self._status.set(TEXT["update_available"].format(version=release.version))
            if release.portable_url or release.setup_url:
                self._install_button.state(["!disabled"])
                self._manual_button.state(["!disabled"])
        else:
            self._status.set(TEXT["update_latest"].format(version=__version__))

    def install(self) -> None:
        if self._busy or not self._release or not self._release.is_newer:
            return
        if not messagebox.askyesno(TEXT["update_title"], TEXT["update_confirm"],
                                   parent=self.window):
            return
        self._busy = True
        self._cancel.clear()
        self._handoff = None
        self._failure = None
        self._status.set(TEXT["update_downloading"])
        self._progress.configure(mode="indeterminate", value=0)
        self._progress.grid()
        self._progress.start(60)
        for button in (self._check_button, self._install_button, self._manual_button):
            button.state(["disabled"])
        self._cancel_button.state(["!disabled"])
        threading.Thread(target=self._install_worker, name="amdl-update-install",
                         daemon=True).start()

    def _install_worker(self) -> None:
        release = self._release
        assert release is not None
        try:
            handoff = update.prepare(release, proxy_setting=self._proxy_setting,
                                     proxy_password=self._proxy_password,
                                     progress=self._on_progress, cancel=self._cancel)
        except Exception as exc:  # surfaced on the Tk thread
            self._post(lambda exc=exc: self._install_failed(exc))
            return
        self._post(lambda: self._install_ready(handoff))

    def _on_progress(self, done: int, total: int | None) -> None:
        # Throttle paints so a fast resume does not spam the event queue; the worker thread
        # never touches Tk widgets directly.
        now = time.monotonic()
        if total is None:
            self._post(lambda: self._paint_progress(done, None), force=True)
            return
        if now - self._last_paint < 0.05 and done < total:
            return
        self._last_paint = now
        self._post(lambda: self._paint_progress(done, total), force=True)

    def _paint_progress(self, done: int, total: int | None) -> None:
        if not self._busy or self._cancel.is_set():
            return
        if total is None:
            self._progress.configure(mode="indeterminate")
            if not self._progress.instate(("determinate",)):
                self._progress.start(60)
            self._status.set(TEXT["update_progress_indeterminate"])
        else:
            self._progress.stop()
            self._progress.configure(mode="determinate", maximum=total, value=done)
            self._status.set(TEXT["update_progress"].format(
                done=format_size(done), total=format_size(total)))

    def _install_ready(self, handoff: tuple[bool, update.Path, update.Path]) -> None:
        self._handoff = handoff
        if self._cancel.is_set():
            self._install_failed(update.UpdateCancelled("cancelled"))
            return
        portable, downloaded, target = handoff
        try:
            update.launch_swap(portable, downloaded, target)
        except Exception as exc:  # swap script or process spawn failed
            self._install_failed(exc)
            return
        # Record the hand-off so the relaunched build can confirm the update (or report the
        # rollback) even when this close path never runs again. Best effort, never raises.
        version = self._release.version if self._release else ""
        update.note_pending_update(version)
        self._busy = False
        self._progress.grid_remove()
        self._close()
        self._on_install()

    def _install_failed(self, exc: BaseException) -> None:
        self._busy = False
        self._failure = exc
        self._cancel.set()
        self._progress.stop()
        self._progress.grid_remove()
        self._cancel_button.state(["disabled"])
        self._check_button.state(["!disabled"])
        self._install_button.state(["!disabled"])
        self._manual_button.state(["!disabled"])
        phase = getattr(exc, "phase", None)
        if phase == "cancelled":
            self._status.set(TEXT["update_canceled"])
            return
        self._status.set(headline_for(exc) + " " + TEXT["update_failed_hint"])

    def _request_cancel(self) -> None:
        if not self._busy:
            return
        self._cancel.set()
        self._cancel_button.state(["disabled"])
        self._status.set(TEXT["update_cancelling"])

    def _post(self, action, force: bool = False) -> None:
        # Thread-safe: only enqueue. The Tk-thread poll runs ``action``. ``force`` is kept for
        # call-site readability; throttling is done by the caller before posting.
        self._q.put(action)

    def open_page(self) -> None:
        if self._release and self._release.page_url:
            webbrowser.open(self._release.page_url)

    def _close(self) -> None:
        self._busy = False
        self._dismissed = True
        self._cancel.set()
        if self._poll_id is not None:
            try:
                self.window.after_cancel(self._poll_id)
            except tk.TclError:  # pragma: no cover - already gone
                pass
            self._poll_id = None
        try:
            self._progress.stop()
        except tk.TclError:  # pragma: no cover - already gone
            pass
        try:
            self.window.grab_release()
        except tk.TclError:  # pragma: no cover - already gone
            pass
        try:
            self.window.destroy()
        except tk.TclError:  # pragma: no cover - already gone
            pass


__all__ = ["UpdateDialog", "headline_for"]
