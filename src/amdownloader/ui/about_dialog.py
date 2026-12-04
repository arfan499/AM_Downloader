"""About window: who made this, where, and where the source lives."""

from __future__ import annotations

import tkinter as tk
import webbrowser
from tkinter import ttk

from amdownloader import APP_NAME, __version__
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import style_window

GITHUB_URL = "https://github.com/arfan499/AM_Downloader"
AUTHOR = "Arfan Mahmood"
COUNTRY = "Pakistan"


class AboutDialog:
    """A small modal window; no result, just information."""

    def __init__(self, parent: tk.Misc) -> None:
        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["about_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._close)
        self.window.columnconfigure(0, weight=1)

        ttk.Label(self.window, text=APP_NAME, style="AboutTitle.TLabel").grid(
            row=0, column=0, sticky="w", padx=18, pady=(18, 2))
        ttk.Label(self.window, text=TEXT["about_version"].format(version=__version__)).grid(
            row=1, column=0, sticky="w", padx=18)

        ttk.Separator(self.window, orient="horizontal").grid(
            row=2, column=0, sticky="ew", padx=18, pady=10)

        ttk.Label(self.window,
                  text=TEXT["about_designer"].format(author=AUTHOR)).grid(
            row=3, column=0, sticky="w", padx=18)
        ttk.Label(self.window, text=TEXT["about_country"].format(country=COUNTRY)).grid(
            row=4, column=0, sticky="w", padx=18, pady=(0, 8))

        link = ttk.Label(self.window, text=GITHUB_URL, style="Link.TLabel",
                         cursor="hand2")
        link.grid(row=5, column=0, sticky="w", padx=18)
        link.bind("<Button-1>", lambda _event: self._open_github())

        ttk.Label(self.window, text=TEXT["about_license"]).grid(
            row=6, column=0, sticky="w", padx=18, pady=(8, 0))
        ttk.Label(self.window, text=TEXT["about_built_with"]).grid(
            row=7, column=0, sticky="w", padx=18, pady=(0, 14))

        ttk.Button(self.window, text=TEXT["about_close"], command=self._close).grid(
            row=8, column=0, sticky="e", padx=18, pady=(0, 16))

        self.window.bind("<Escape>", lambda _event: self._close())
        self.window.grab_set()
        self.window.focus_set()

    def _open_github(self) -> None:
        try:
            webbrowser.open(GITHUB_URL)
        except Exception:  # pragma: no cover - no browser configured
            pass

    def _close(self) -> None:
        try:
            self.window.grab_release()
        except tk.TclError:  # pragma: no cover - already gone
            pass
        self.window.destroy()


__all__ = ["AboutDialog", "AUTHOR", "COUNTRY", "GITHUB_URL"]
