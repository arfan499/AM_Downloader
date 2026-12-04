"""Modal "add download" dialog: one URL, optional name, folder, connections.

Validation is pure (``urlutil.split_url``): the OK button stays disabled until the URL is a
fetchable http(s) URL with a host.  The dialog owns its widgets and exposes ``result`` once
the parent's ``wait_window`` returns.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, ttk

from amdownloader.app.settings import MAX_CONNS, MIN_CONNS
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import style_window
from amdownloader.util.urlutil import split_url


class AddDialog:
    """A modal toplevel; ``result`` is ``None`` until OK is pressed."""

    def __init__(self, parent: tk.Misc, default_folder: str = "",
                 max_conns: int = 8, initial_url: str = "") -> None:
        self.result: dict[str, object] | None = None
        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["add_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.window.columnconfigure(1, weight=1)

        self._url_var = tk.StringVar(master=self.window, value=initial_url)
        self._filename_var = tk.StringVar(master=self.window)
        self._folder_var = tk.StringVar(master=self.window, value=default_folder)
        self._conns_var = tk.StringVar(master=self.window, value=str(max_conns))
        self._error_var = tk.StringVar(master=self.window)

        ttk.Label(self.window, text=TEXT["add_url"]).grid(
            row=0, column=0, sticky="w", padx=10, pady=(10, 2))
        url_entry = ttk.Entry(self.window, textvariable=self._url_var, width=52)
        url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=(10, 2))
        ttk.Label(self.window, text=TEXT["add_url_hint"]).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=(0, 10))

        ttk.Label(self.window, text=TEXT["add_filename"]).grid(
            row=2, column=0, sticky="w", padx=10, pady=(8, 2))
        ttk.Entry(self.window, textvariable=self._filename_var).grid(
            row=2, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=(8, 2))
        ttk.Label(self.window, text=TEXT["add_filename_hint"]).grid(
            row=3, column=1, columnspan=2, sticky="w", padx=(0, 10))

        ttk.Label(self.window, text=TEXT["add_folder"]).grid(
            row=4, column=0, sticky="w", padx=10, pady=(8, 2))
        ttk.Entry(self.window, textvariable=self._folder_var).grid(
            row=4, column=1, sticky="ew", pady=(8, 2))
        ttk.Button(self.window, text=TEXT["add_browse"], command=self._browse).grid(
            row=4, column=2, padx=(6, 10), pady=(8, 2))

        ttk.Label(self.window, text=TEXT["add_conns"]).grid(
            row=5, column=0, sticky="w", padx=10, pady=(8, 2))
        ttk.Spinbox(self.window, from_=MIN_CONNS, to=MAX_CONNS, width=6,
                    textvariable=self._conns_var).grid(
            row=5, column=1, sticky="w", pady=(8, 2))

        self._error_label = ttk.Label(self.window, textvariable=self._error_var,
                                      foreground="#b3261e", wraplength=380)
        self._error_label.grid(row=6, column=0, columnspan=3, sticky="w",
                               padx=10, pady=(8, 0))

        buttons = ttk.Frame(self.window)
        buttons.grid(row=7, column=0, columnspan=3, sticky="e", padx=10, pady=(12, 10))
        self._ok_button = ttk.Button(buttons, text=TEXT["add_ok"], command=self._on_ok)
        self._ok_button.grid(row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text=TEXT["add_cancel"], command=self._on_cancel).grid(
            row=0, column=1)

        self._url_var.trace_add("write", lambda *_args: self._validate())
        self.window.bind("<Return>", lambda _event: self._on_ok())
        self.window.bind("<Escape>", lambda _event: self._on_cancel())
        self._validate()
        self.window.grab_set()
        url_entry.focus_set()

    # -- validation --------------------------------------------------------

    def _validate(self) -> tuple[str | None, str | None]:
        """Return ``(url, error)``; error is a user-facing message for the label."""
        text = self._url_var.get().strip()
        if not text:
            return None, None
        try:
            split_url(text)
        except ValueError as exc:
            message = str(exc)
            if "scheme" in message:
                return None, TEXT["add_error_scheme"]
            if "host" in message:
                return None, TEXT["add_error_host"]
            return None, message
        return text, None

    def _valid(self) -> bool:
        url, error = self._validate()
        self._error_var.set(error or "")
        if url is None:
            self._ok_button.state(["disabled"])
            return False
        self._ok_button.state(["!disabled"])
        return True

    # -- actions -----------------------------------------------------------

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(parent=self.window,
                                         initialdir=self._folder_var.get() or None)
        if chosen:
            self._folder_var.set(chosen)

    def _on_ok(self) -> None:
        if not self._valid():
            return
        url, _ = self._validate()
        folder = self._folder_var.get().strip()
        if not folder:
            self._error_var.set(TEXT["add_error_folder"])
            return
        try:
            conns = max(MIN_CONNS, min(MAX_CONNS, int(self._conns_var.get())))
        except ValueError:
            conns = MAX_CONNS
        self.result = {
            "url": url,
            "folder": folder,
            "filename": self._filename_var.get().strip() or None,
            "conns": conns,
        }
        self._destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self._destroy()

    def _destroy(self) -> None:
        try:
            self.window.grab_release()
        except tk.TclError:  # pragma: no cover - window already gone
            pass
        self.window.destroy()


__all__ = ["AddDialog"]
