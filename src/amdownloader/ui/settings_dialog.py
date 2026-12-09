"""Modal settings dialog backed by :mod:`amdownloader.app.settings`.

The dialog never writes to disk itself; it returns a new :class:`Settings` in ``result``
and the window saves it, so persistence stays in one place.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import filedialog, ttk

from amdownloader.app import update as app_update
from amdownloader.app.settings import (
    MAX_CONCURRENT,
    MAX_CONNS,
    MIN_CONCURRENT,
    MIN_CONNS,
    THEMES,
    Settings,
)
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import resolve_mode, style_window

#: Combobox label -> settings value.  "Auto" means "follow the Windows app theme".
THEME_LABELS = {
    "light": "Light",
    "dark": "Dark",
    "auto": "Auto (follow Windows)",
}
THEME_VALUES = {label: value for value, label in THEME_LABELS.items()}


class SettingsDialog:
    """A modal toplevel; ``result`` is ``None`` until OK is pressed."""

    def __init__(self, parent: tk.Misc, settings: Settings) -> None:
        self.result: Settings | None = None
        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["settings_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.window.columnconfigure(1, weight=1)

        self._folder_var = tk.StringVar(value=settings.default_folder)
        self._conns_var = tk.StringVar(value=str(settings.max_conns))
        self._concurrent_var = tk.StringVar(value=str(settings.max_concurrent))
        self._clipboard_var = tk.BooleanVar(value=settings.clipboard_monitor)
        self._auto_var = tk.BooleanVar(value=settings.auto_conns)
        self._startup_var = tk.BooleanVar(value=settings.start_with_windows)
        self._tray_var = tk.BooleanVar(value=settings.close_to_tray)
        self._api_var = tk.BooleanVar(value=settings.browser_api)
        self._token_var = tk.StringVar(value=settings.api_token)
        self._proxy_var = tk.StringVar(value=settings.proxy)
        self._auto_update_var = tk.StringVar(value=settings.auto_update)
        self._theme_var = tk.StringVar(value=THEME_LABELS.get(settings.theme,
                                                            TEXT["settings_theme_light"]))
        self._error_var = tk.StringVar()

        ttk.Label(self.window, text=TEXT["settings_folder"]).grid(
            row=0, column=0, sticky="w", padx=10, pady=(10, 4))
        ttk.Entry(self.window, textvariable=self._folder_var, width=48).grid(
            row=0, column=1, sticky="ew", pady=(10, 4))
        ttk.Button(self.window, text=TEXT["add_browse"], command=self._browse).grid(
            row=0, column=2, padx=(6, 10), pady=(10, 4))

        ttk.Label(self.window, text=TEXT["settings_conns"]).grid(
            row=1, column=0, sticky="w", padx=10, pady=4)
        ttk.Spinbox(self.window, from_=MIN_CONNS, to=MAX_CONNS, width=6,
                    textvariable=self._conns_var).grid(row=1, column=1, sticky="w", pady=4)
        ttk.Checkbutton(self.window, text=TEXT["settings_auto_conns"],
                        variable=self._auto_var).grid(row=1, column=2, sticky="w",
                                                      padx=(8, 10), pady=4)

        ttk.Label(self.window, text=TEXT["settings_concurrent"]).grid(
            row=2, column=0, sticky="w", padx=10, pady=4)
        ttk.Spinbox(self.window, from_=MIN_CONCURRENT, to=MAX_CONCURRENT, width=6,
                    textvariable=self._concurrent_var).grid(row=2, column=1, sticky="w",
                                                            pady=4)

        ttk.Checkbutton(self.window, text=TEXT["settings_clipboard"],
                        variable=self._clipboard_var).grid(
            row=3, column=0, columnspan=3, sticky="w", padx=10, pady=4)
        ttk.Checkbutton(self.window, text=TEXT["settings_startup"],
                        variable=self._startup_var).grid(
            row=4, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))
        ttk.Checkbutton(self.window, text=TEXT["settings_close_to_tray"],
                        variable=self._tray_var).grid(
            row=5, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))
        ttk.Checkbutton(self.window, text=TEXT["settings_browser_api"],
                        variable=self._api_var).grid(
            row=6, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))

        ttk.Label(self.window, text=TEXT["settings_api_token"]).grid(
            row=7, column=0, sticky="w", padx=10, pady=4)
        token_entry = ttk.Entry(self.window, textvariable=self._token_var, width=40,
                                state="readonly")
        token_entry.grid(row=7, column=1, sticky="w", pady=4)
        ttk.Button(self.window, text=TEXT["settings_copy"],
                   command=self._copy_token).grid(row=7, column=2, sticky="w",
                                                  padx=(6, 10), pady=4)

        ttk.Label(self.window, text=TEXT["settings_theme"]).grid(
            row=8, column=0, sticky="w", padx=10, pady=4)
        theme_labels = list(THEME_LABELS.values())
        ttk.Combobox(self.window, textvariable=self._theme_var, values=theme_labels,
                     state="readonly", width=22).grid(row=8, column=1, sticky="w", pady=4)
        ttk.Label(self.window, text=TEXT["settings_proxy"]).grid(
            row=9, column=0, sticky="w", padx=10, pady=4)
        ttk.Entry(self.window, textvariable=self._proxy_var, width=30).grid(
            row=9, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=4)

        ttk.Label(self.window, text=TEXT["settings_auto_update"]).grid(
            row=10, column=0, sticky="nw", padx=10, pady=4)
        auto_update_frame = ttk.Frame(self.window)
        auto_update_frame.grid(row=10, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(auto_update_frame, text=TEXT["settings_auto_update_ask"],
                        variable=self._auto_update_var, value="ask").grid(
            row=0, column=0, sticky="w")
        ttk.Radiobutton(auto_update_frame, text=TEXT["settings_auto_update_auto"],
                        variable=self._auto_update_var, value="auto").grid(
            row=1, column=0, sticky="w")

        ttk.Label(
            self.window,
            text=TEXT["settings_theme_current"].format(
                mode=resolve_mode(settings.theme).capitalize()),
        ).grid(row=11, column=1, columnspan=2, sticky="w", padx=(0, 10))

        ttk.Label(self.window, textvariable=self._error_var, foreground="#b3261e").grid(
            row=12, column=0, columnspan=3, sticky="w", padx=10, pady=(6, 0))

        buttons = ttk.Frame(self.window)
        buttons.grid(row=13, column=0, columnspan=3, sticky="e", padx=10, pady=(12, 10))
        ttk.Button(buttons, text=TEXT["settings_ok"], command=self._on_ok).grid(
            row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text=TEXT["settings_cancel"], command=self._on_cancel).grid(
            row=0, column=1)

        self.window.bind("<Return>", lambda _event: self._on_ok())
        self.window.bind("<Escape>", lambda _event: self._on_cancel())
        self.window.grab_set()

    # -- actions -----------------------------------------------------------

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(parent=self.window,
                                         initialdir=self._folder_var.get() or None)
        if chosen:
            self._folder_var.set(chosen)

    def _copy_token(self) -> None:
        self.window.clipboard_clear()
        self.window.clipboard_append(self._token_var.get())

    def _on_ok(self) -> None:
        folder = self._folder_var.get().strip()
        if not folder:
            self._error_var.set(TEXT["add_error_folder"])
            return
        try:
            conns = int(self._conns_var.get())
            concurrent = int(self._concurrent_var.get())
        except ValueError:
            self._error_var.set(TEXT["settings_bad_number"])
            return
        theme = THEME_VALUES.get(self._theme_var.get(), "light")
        if theme not in THEMES:  # pragma: no cover - combobox is read-only
            theme = "light"
        proxy = self._proxy_var.get().strip()
        if app_update.validate_proxy_setting(proxy) is not None:
            self._error_var.set(TEXT["settings_proxy_bad"])
            return
        self.result = Settings(
            default_folder=folder,
            max_conns=max(MIN_CONNS, min(MAX_CONNS, conns)),
            max_concurrent=max(MIN_CONCURRENT, min(MAX_CONCURRENT, concurrent)),
            clipboard_monitor=bool(self._clipboard_var.get()),
            theme=theme,
            auto_conns=bool(self._auto_var.get()),
            start_with_windows=bool(self._startup_var.get()),
            close_to_tray=bool(self._tray_var.get()),
            browser_api=bool(self._api_var.get()),
            api_token=self._token_var.get(),
            proxy=proxy,
            auto_update=self._auto_update_var.get(),
        ).normalized()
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
        # Destroy widgets before releasing their Tcl variables. The dialog object may
        # outlive its Toplevel, so drop its references while the parent interpreter
        # is still alive rather than leaving Variable.__del__ to run later.
        for name in (
            "_folder_var", "_conns_var", "_concurrent_var", "_clipboard_var",
            "_auto_var", "_startup_var", "_tray_var", "_api_var", "_token_var",
            "_theme_var", "_proxy_var", "_auto_update_var", "_error_var",
        ):
            setattr(self, name, None)


__all__ = ["SettingsDialog"]
