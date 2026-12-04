"""Update window: check, then install and restart."""

from __future__ import annotations

import threading
import tkinter as tk
import webbrowser
from tkinter import messagebox, ttk

from amdownloader import __version__
from amdownloader.app import update
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import style_window


class UpdateDialog:
    """Modal window; performs the check on a worker thread so Tk never blocks."""

    def __init__(self, parent: tk.Misc, on_install) -> None:
        self._on_install = on_install
        self._release: update.Release | None = None
        self._busy = False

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
        ttk.Label(self.window, textvariable=self._status, wraplength=420).grid(
            row=1, column=0, sticky="w", padx=16, pady=(0, 10))

        buttons = ttk.Frame(self.window)
        buttons.grid(row=2, column=0, sticky="e", padx=16, pady=(0, 14))
        self._check_button = ttk.Button(buttons, text=TEXT["update_check"], command=self.check)
        self._check_button.grid(row=0, column=0, padx=(0, 6))
        self._install_button = ttk.Button(buttons, text=TEXT["update_install"],
                                          command=self.install, state="disabled")
        self._install_button.grid(row=0, column=1, padx=(0, 6))
        ttk.Button(buttons, text=TEXT["about_close"], command=self._close).grid(row=0, column=2)

        self.window.grab_set()
        self.check()

    # -- actions -----------------------------------------------------------

    def check(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._status.set(TEXT["update_checking"])
        self._install_button.state(["disabled"])
        threading.Thread(target=self._check_worker, name="amdl-update-check",
                         daemon=True).start()

    def _check_worker(self) -> None:
        result = update.check()
        try:
            self.window.after(0, lambda: self._checked(result))
        except tk.TclError:  # pragma: no cover - window closed while checking
            pass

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
        else:
            self._status.set(TEXT["update_latest"].format(version=__version__))

    def install(self) -> None:
        if not self._release or not self._release.is_newer:
            return
        if not messagebox.askyesno(TEXT["update_title"], TEXT["update_confirm"],
                                   parent=self.window):
            return
        self._status.set(TEXT["update_downloading"])
        self.window.update_idletasks()
        try:
            update.apply(self._release)
        except Exception as exc:
            messagebox.showerror(TEXT["update_title"], str(exc), parent=self.window)
            self._status.set(TEXT["update_failed"].format(message=exc))
            return
        self._close()
        self._on_install()

    def open_page(self) -> None:
        if self._release and self._release.page_url:
            webbrowser.open(self._release.page_url)

    def _close(self) -> None:
        try:
            self.window.grab_release()
        except tk.TclError:  # pragma: no cover - already gone
            pass
        self.window.destroy()


__all__ = ["UpdateDialog"]
