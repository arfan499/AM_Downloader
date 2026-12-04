"""The main window: toolbar, download table, details pane and status bar.

The widget tree is pure presentation.  Everything that can block (network, SQLite) runs
in :class:`~amdownloader.app.controller.DownloadController` threads; this file only reads
the controller's in-memory snapshot and consumes events on the Tk thread.
"""

from __future__ import annotations

import os
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import messagebox, ttk

from amdownloader.app.controller import STATE_REMOVED, DownloadController, DownloadView
from amdownloader.app.events import Event, Failed, Finished, LogLine, Progress, StateChanged
from amdownloader.app.settings import Settings, ensure_api_token, save_settings
from amdownloader.app.local_api import LocalApi
from amdownloader.app.startup import set_enabled as set_start_with_windows
from amdownloader.ui import presenters
from amdownloader.ui.add_dialog import AddDialog
from amdownloader.ui.about_dialog import AboutDialog
from amdownloader.ui.pump import EventPump
from amdownloader.ui.settings_dialog import SettingsDialog
from amdownloader.ui.update_dialog import UpdateDialog
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import apply_theme, resolve_mode, tag_colors
from amdownloader.util.urlutil import is_http_url

COLUMNS = (
    ("name", "column_name", 260, True),
    ("size", "column_size", 90, False),
    ("progress", "column_progress", 90, False),
    ("speed", "column_speed", 95, False),
    ("conns", "column_conns", 70, False),
    ("eta", "column_eta", 85, False),
    ("state", "column_state", 100, False),
    ("host", "column_host", 170, False),
)
REFRESH_MS = 1000
MESSAGE_SECONDS = 6.0
MIN_WIDTH = 900
MIN_HEIGHT = 560
BASE_WIDTH = 1024
BASE_HEIGHT = 640


class MainWindow:
    """Owns the root window's widgets and the event pump."""

    def __init__(self, root: tk.Tk, controller: DownloadController,
                 settings: Settings) -> None:
        self.root = root
        self.controller = controller
        self.settings = settings
        self._live: dict[str, Progress] = {}
        self._views: dict[str, DownloadView] = {}
        self._closed = False
        self._refresh_id: str | None = None
        self._message = ""
        self._message_until = 0.0
        self._clipboard_seen = ""
        self._clipboard_busy = False
        self._api: LocalApi | None = None

        self.root.title(TEXT["app_title"])
        self.root.minsize(MIN_WIDTH, MIN_HEIGHT)
        self.theme = apply_theme(root, settings.theme)
        self._apply_geometry()

        self._build()
        self.pump = EventPump(root, controller.bus, self.handle_event)
        self.pump.start()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_request)
        self._sync_rows()
        self._update_details()
        self._update_status()
        self._schedule_refresh()
        self._start_local_api()
        self._check_updates_on_start()

    # -- construction ------------------------------------------------------

    def _apply_geometry(self) -> None:
        """Size the window in real pixels so 150 % scaling does not clip the columns."""
        width = self.theme.px(BASE_WIDTH)
        height = self.theme.px(BASE_HEIGHT)
        try:
            screen_width = self.root.winfo_screenwidth()
            screen_height = self.root.winfo_screenheight()
            width = min(width, max(MIN_WIDTH, int(screen_width * 0.9)))
            height = min(height, max(MIN_HEIGHT, screen_height - self.theme.px(120)))
        except tk.TclError:  # pragma: no cover - headless Tk
            pass
        self.root.geometry(f"{max(MIN_WIDTH, width)}x{max(MIN_HEIGHT, height)}")

    def _build(self) -> None:
        self.root.rowconfigure(1, weight=1)
        self.root.columnconfigure(0, weight=1)
        self._build_toolbar()
        self._build_table()
        self._build_details()
        self._build_status_bar()
        self._configure_tags()
        self._update_buttons()

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self.root, style="Toolbar.TFrame", padding=(8, 6))
        bar.grid(row=0, column=0, sticky="ew")
        specs = (
            ("toolbar_add", self._on_add),
            ("toolbar_pause", self._on_pause),
            ("toolbar_resume", self._on_resume),
            ("toolbar_remove", self._on_remove),
            ("toolbar_settings", self._on_settings),
            ("toolbar_about", self._on_about),
            ("toolbar_update", self._on_update),
            ("toolbar_quit", self.close),
        )
        self.buttons: dict[str, ttk.Button] = {}
        for index, (key, command) in enumerate(specs):
            button = ttk.Button(bar, text=TEXT[key], command=command)
            button.grid(row=0, column=index, padx=(0, 6), sticky="w")
            self.buttons[key] = button

    def _build_table(self) -> None:
        frame = ttk.Frame(self.root, padding=(8, 0, 8, 4))
        frame.grid(row=1, column=0, sticky="nsew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        columns = tuple(column[0] for column in COLUMNS)
        self.tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        for name, heading_key, width, stretch in COLUMNS:
            self.tree.heading(name, text=TEXT[heading_key], anchor="w")
            self.tree.column(name, width=self.theme.px(width), minwidth=self.theme.px(width // 2),
                             anchor="w", stretch=stretch)
        self.tree.grid(row=0, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.grid(row=0, column=1, sticky="ns")

        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(xscrollcommand=xscroll.set)
        xscroll.grid(row=1, column=0, sticky="ew")

        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", self._on_double_click)

    def _build_details(self) -> None:
        frame = ttk.LabelFrame(self.root, text=TEXT["details_title"], padding=(10, 6))
        frame.grid(row=2, column=0, sticky="ew", padx=8, pady=(0, 6))
        for column in (1, 3):
            frame.columnconfigure(column, weight=1)

        self._detail_hint = ttk.Label(frame, text=TEXT["details_none"])
        self._detail_hint.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 4))

        self._detail_vars: dict[str, tk.StringVar] = {
            "file": tk.StringVar(master=self.root), "folder": tk.StringVar(master=self.root),
            "size": tk.StringVar(master=self.root),
            "progress": tk.StringVar(master=self.root),
            "speed": tk.StringVar(master=self.root), "eta": tk.StringVar(master=self.root),
            "conns": tk.StringVar(master=self.root), "state": tk.StringVar(master=self.root),
            "error": tk.StringVar(master=self.root),
        }
        rows = (("file", "details_file", "size", "details_size"),
                ("folder", "details_folder", "progress", "details_progress"),
                ("speed", "details_speed", "eta", "details_eta"),
                ("conns", "details_conns", "state", "details_state"))
        for index, (left_key, left_label, right_key, right_label) in enumerate(rows, start=1):
            ttk.Label(frame, text=TEXT[left_label]).grid(
                row=index, column=0, sticky="w", padx=(0, 4))
            ttk.Label(frame, textvariable=self._detail_vars[left_key]).grid(
                row=index, column=1, sticky="w", padx=(0, 18))
            ttk.Label(frame, text=TEXT[right_label]).grid(
                row=index, column=2, sticky="w", padx=(0, 4))
            ttk.Label(frame, textvariable=self._detail_vars[right_key]).grid(
                row=index, column=3, sticky="w")

        ttk.Label(frame, text=TEXT["details_error"]).grid(row=5, column=0, sticky="w",
                                                          padx=(0, 4))
        ttk.Label(frame, textvariable=self._detail_vars["error"]).grid(
            row=5, column=1, columnspan=3, sticky="w")

        self._progress_var = tk.DoubleVar(master=self.root, value=0.0)
        self.progressbar = ttk.Progressbar(
            frame, orient="horizontal", mode="determinate", maximum=100.0,
            variable=self._progress_var, style="Progressbar.Horizontal.TProgressbar")
        self.progressbar.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(6, 0))

    def _build_status_bar(self) -> None:
        self._status_var = tk.StringVar(master=self.root, value=TEXT["status_empty"])
        label = ttk.Label(self.root, textvariable=self._status_var, style="Status.TLabel",
                          anchor="w")
        label.grid(row=3, column=0, sticky="ew")

    def _configure_tags(self) -> None:
        for state, colour in tag_colors(self.settings.theme).items():
            self.tree.tag_configure(state, foreground=colour)

    # -- controller events (Tk thread) -------------------------------------

    def handle_event(self, event: Event) -> None:
        if isinstance(event, Progress):
            self._live[event.download_id] = event
            self._update_row(event.download_id)
        elif isinstance(event, Finished):
            self._live[event.download_id] = Progress(
                download_id=event.download_id, downloaded=event.size, total=event.size,
                speed=0.0, active_workers=0, elapsed=event.elapsed)
            self._show_message(TEXT["status_finished"].format(
                name=presenters.name_label(event.path)))
            self._sync_rows()
        elif isinstance(event, Failed):
            self._show_message(TEXT["status_failed"].format(message=event.message))
            self._sync_rows()
        elif isinstance(event, StateChanged):
            if event.state == STATE_REMOVED:
                self._live.pop(event.download_id, None)
                self.pump.forget(event.download_id)
            self._sync_rows()
        elif isinstance(event, LogLine):
            self._show_message(event.message)
        self._update_details()
        self._update_status()

    # -- table -------------------------------------------------------------

    def _row_values(self, view: DownloadView) -> tuple[str, ...]:
        live = self._live.get(view.id)
        downloaded = live.downloaded if live is not None else view.downloaded
        total = live.total if live is not None and live.total is not None else view.size
        speed = live.speed if live is not None else 0.0
        running = view.state == "active"
        if view.state == "complete":
            percent = "100.0%"
            eta_text = TEXT["not_available"]
            speed_text = TEXT["not_available"]
        elif running:
            percent = presenters.percent_text(downloaded, total)
            eta_text = presenters.format_eta(presenters.eta_seconds(downloaded, total, speed))
            speed_text = presenters.format_speed(speed)
        else:
            percent = presenters.percent_text(downloaded, total)
            eta_text = TEXT["not_available"]
            speed_text = TEXT["not_available"]
        return (
            presenters.name_label(view.path, view.name),
            presenters.format_size(view.size),
            percent,
            speed_text,
            presenters.connections_text(
                live.active_workers if live is not None else 0, view.conns),
            eta_text,
            presenters.state_label(view.state),
            view.host or TEXT["not_available"],
        )

    def _sync_rows(self) -> None:
        """Reconcile the Treeview with the controller snapshot (structure + values)."""
        views = self.controller.list()
        self._views = {view.id: view for view in views}
        seen: set[str] = set()
        for view in views:
            seen.add(view.id)
            values = self._row_values(view)
            if self.tree.exists(view.id):
                self.tree.item(view.id, values=values, tags=(view.state,))
            else:
                self.tree.insert("", "end", iid=view.id, values=values, tags=(view.state,))
        for iid in tuple(self.tree.get_children()):
            if iid not in seen:
                self.tree.delete(iid)
                self._live.pop(iid, None)
        for iid in list(self._live):
            if iid not in seen:
                self._live.pop(iid, None)
        self._update_buttons()

    def _update_row(self, download_id: str) -> None:
        view = self._views.get(download_id)
        if view is None or not self.tree.exists(download_id):
            return
        self.tree.item(download_id, values=self._row_values(view))

    # -- selection / details ----------------------------------------------

    def _selected_id(self) -> str | None:
        selection = self.tree.selection()
        return selection[0] if selection else None

    def _on_select(self, _event: object = None) -> None:
        self._update_buttons()
        self._update_details()

    def _update_buttons(self) -> None:
        download_id = self._selected_id()
        view = self._views.get(download_id) if download_id else None
        state = view.state if view is not None else None
        self.buttons["toolbar_pause"].state(
            ["!disabled"] if state in ("active", "queued") else ["disabled"])
        self.buttons["toolbar_resume"].state(
            ["!disabled"] if state in ("paused", "failed", "canceled") else ["disabled"])
        self.buttons["toolbar_remove"].state(
            ["!disabled"] if view is not None else ["disabled"])

    def _update_details(self) -> None:
        download_id = self._selected_id()
        view = self._views.get(download_id) if download_id else None
        if view is None:
            self._detail_hint.configure(text=TEXT["details_none"])
            for variable in self._detail_vars.values():
                variable.set(TEXT["not_available"])
            self._progress_var.set(0.0)
            return
        self._detail_hint.configure(text="")
        live = self._live.get(view.id)
        downloaded = live.downloaded if live is not None else view.downloaded
        total = live.total if live is not None and live.total is not None else view.size
        speed = live.speed if live is not None else 0.0
        values = {
            "file": presenters.name_label(view.path, view.name),
            "folder": os.fspath(Path(view.path).parent),
            "size": presenters.format_size(view.size),
            "progress": presenters.size_pair(downloaded, total),
            "speed": presenters.format_speed(speed),
            "eta": presenters.format_eta(presenters.eta_seconds(downloaded, total, speed)),
            "conns": str(view.conns),
            "state": presenters.state_label(view.state),
            "error": view.error or "",
        }
        for key, value in values.items():
            self._detail_vars[key].set(value)
        percent = 100.0 if view.state == "complete" else presenters.percent_value(
            downloaded, total)
        self._progress_var.set(percent)

    # -- status bar --------------------------------------------------------

    def _show_message(self, message: str) -> None:
        self._message = message
        self._message_until = time.monotonic() + MESSAGE_SECONDS

    def _update_status(self) -> None:
        if self._message and time.monotonic() < self._message_until:
            self._status_var.set(self._message)
            return
        active = 0
        total_speed = 0.0
        connections = 0
        for view in self._views.values():
            if view.state == "active":
                active += 1
                live = self._live.get(view.id)
                if live is not None:
                    total_speed += max(0.0, live.speed)
                    connections += max(0, live.active_workers)
        self._status_var.set(
            presenters.status_text(total_speed, active, len(self._views), connections))

    # -- periodic refresh --------------------------------------------------

    def _schedule_refresh(self) -> None:
        if self._closed:
            return
        self._refresh_id = self.root.after(REFRESH_MS, self._periodic)

    def _periodic(self) -> None:
        self._refresh_id = None
        if self._closed:
            return
        self._follow_system_theme()
        self._check_clipboard()
        self._sync_rows()
        self._update_details()
        self._update_status()
        self._schedule_refresh()

    def _start_local_api(self) -> None:
        """Serve the browser extension on 127.0.0.1 when the user has it enabled."""
        self.settings = ensure_api_token(self.settings)
        if not self.settings.browser_api:
            return
        self._api = LocalApi(self.settings.api_token, on_add=self._api_add,
                             port=self.settings.api_port)
        if not self._api.start():
            self._show_message(TEXT["api_port_busy"].format(port=self.settings.api_port))
            self._api = None

    def _api_add(self, url: str, filename: str | None, folder: str | None,
                 referer: str | None = None) -> None:
        """Called from the API thread; the controller queues it, Tk is never touched."""
        self.controller.add(url, folder=folder or self.settings.default_folder,
                            filename=filename, referer=referer)

    def _check_updates_on_start(self) -> None:
        """One quiet check at launch; never blocks the window and never nags twice."""
        def worker() -> None:
            try:
                from amdownloader.app import update as update_mod

                release = update_mod.check(timeout=6.0)
            except Exception:  # pragma: no cover - offline is normal
                return
            if release and release.is_newer:
                try:
                    self.root.after(0, lambda: self._show_message(
                        TEXT["update_available"].format(version=release.version)
                        + "  " + TEXT["toolbar_update"]))
                except tk.TclError:  # pragma: no cover - window already gone
                    pass

        threading.Thread(target=worker, name="amdl-update-startup", daemon=True).start()

    def _follow_system_theme(self) -> None:
        """Re-theme while the theme is "auto" and Windows switches light/dark."""
        if self.settings.theme != "auto":
            return
        resolved = resolve_mode("auto")
        if resolved == self.theme.mode:
            return
        self.theme = apply_theme(self.root, "auto")
        self._configure_tags()
        self._sync_rows()

    def _check_clipboard(self) -> None:
        """Offer a download when a URL lands on the clipboard (Settings > clipboard).

        Never steals focus mid-dialog, never re-prompts for the same text, and never blocks
        the pump loop: the dialog is opened from an ``after`` callback.
        """
        if not self.settings.clipboard_monitor or self._clipboard_busy:
            return
        try:
            if self.root.grab_current() is not None:
                return
            text = self.root.clipboard_get()
        except tk.TclError:
            return
        if not is_http_url(text):
            return
        url = text.strip()
        if url == self._clipboard_seen:
            return
        self._clipboard_seen = url
        self._clipboard_busy = True
        self.root.after(10, lambda: self._offer_clipboard(url))

    def _offer_clipboard(self, url: str) -> None:
        try:
            self._on_add(initial_url=url)
        finally:
            self._clipboard_busy = False

    # -- toolbar actions ---------------------------------------------------

    def _on_add(self, initial_url: str = "") -> None:
        dialog = AddDialog(self.root, default_folder=self.settings.default_folder,
                           max_conns=self.settings.max_conns, initial_url=initial_url)
        self.root.wait_window(dialog.window)
        if dialog.result is None:
            return
        try:
            self.controller.add(**dialog.result)
        except ValueError as exc:
            messagebox.showerror(TEXT["error_title"],
                                 TEXT["add_rejected"].format(message=exc), parent=self.root)

    def _on_pause(self) -> None:
        download_id = self._selected_id()
        if download_id:
            self.controller.pause(download_id)

    def _on_resume(self) -> None:
        download_id = self._selected_id()
        if download_id:
            self.controller.resume(download_id)

    def _on_remove(self) -> None:
        download_id = self._selected_id()
        if download_id:
            self.controller.remove(download_id)

    def _on_update(self) -> None:
        dialog = UpdateDialog(self.root, on_install=self.close)
        self.root.wait_window(dialog.window)

    def _on_about(self) -> None:
        dialog = AboutDialog(self.root)
        self.root.wait_window(dialog.window)

    def _on_close_request(self) -> None:
        """The window's X button.

        Closing the window of a download manager should not stop a 6 GB transfer, so by
        default it minimises and downloads continue. Quit in the toolbar is the real exit.
        """
        if self.settings.close_to_tray:
            self._show_message(TEXT["status_minimised"])
            self.root.iconify()
            return
        self.close()

    def _on_settings(self) -> None:
        dialog = SettingsDialog(self.root, self.settings)
        self.root.wait_window(dialog.window)
        if dialog.result is None:
            return
        try:
            save_settings(dialog.result)
        except OSError as exc:
            messagebox.showerror(TEXT["error_title"],
                                 TEXT["settings_rejected"].format(message=exc),
                                 parent=self.root)
            return
        self.settings = dialog.result
        self.theme = apply_theme(self.root, self.settings.theme)
        self._configure_tags()
        self.controller.apply_settings(self.settings)
        if self._api is not None:
            self._api.stop()
            self._api = None
        self._start_local_api()
        if not set_start_with_windows(self.settings.start_with_windows):
            # Registry refused (policy, locked hive): do not silently pretend it worked.
            self.settings = replace(self.settings,
                                    start_with_windows=not self.settings.start_with_windows)
            try:
                save_settings(self.settings)
            except OSError:  # pragma: no cover - disk trouble already surfaced elsewhere
                pass
            messagebox.showwarning(TEXT["error_title"], TEXT["settings_startup_failed"],
                                   parent=self.root)
        self._sync_rows()

    def _on_double_click(self, event: tk.Event) -> None:
        download_id = self._selected_id()
        if download_id is None:
            return
        view = self._views.get(download_id)
        if view is None:
            return
        folder = os.fspath(Path(view.path).parent)
        try:
            os.startfile(folder)  # type: ignore[attr-defined]
        except OSError:
            messagebox.showerror(TEXT["error_title"],
                                 TEXT["open_folder_failed"].format(path=folder),
                                 parent=self.root)

    # -- shutdown ----------------------------------------------------------

    def close(self) -> None:
        """Stop the pump, close the controller (bounded join) and destroy the window."""
        if self._closed:
            return
        self._closed = True
        self.pump.stop()
        if self._api is not None:
            self._api.stop()
            self._api = None
        if self._refresh_id is not None:
            try:
                self.root.after_cancel(self._refresh_id)
            except tk.TclError:  # pragma: no cover - window already gone
                pass
            self._refresh_id = None
        try:
            self.controller.close(timeout=5.0)
        finally:
            try:
                self.root.destroy()
            except tk.TclError:  # pragma: no cover - already destroyed
                pass


__all__ = ["MainWindow"]
