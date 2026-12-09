"""The main window: toolbar, download table, details pane and status bar.

The widget tree is pure presentation.  Everything that can block (network, SQLite) runs
in :class:`~amdownloader.app.controller.DownloadController` threads; this file only reads
the controller's in-memory snapshot and consumes events on the Tk thread.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import messagebox, ttk

from amdownloader import __version__
from amdownloader.app import update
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
from amdownloader.ui.update_dialog import UpdateDialog, headline_for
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
#: Sidebar categories in display order, each with the model states it covers (empty = all).
CATEGORY_STATES: dict[str, tuple[str, ...]] = {
    "all": (),
    "active": ("active",),
    "queued": ("queued",),
    "paused": ("paused",),
    "completed": ("complete",),
    "failed": ("failed", "canceled"),
}
CATEGORY_TEXT_KEYS: dict[str, str] = {
    "all": "category_all",
    "active": "category_active",
    "queued": "category_queued",
    "paused": "category_paused",
    "completed": "category_completed",
    "failed": "category_failed",
}
SIDEBAR_WIDTH = 110
#: Name of the background auto-update download thread (tests look it up by name).
AUTO_UPDATE_THREAD = "amdl-update-auto"
#: Minimum seconds between two auto-update progress messages on the Tk thread.
AUTO_PROGRESS_INTERVAL_S = 0.25
#: Download states that must never be interrupted by an automatic app restart.
BUSY_STATES = ("active", "queued")


def queue_is_busy(views) -> bool:
    """True while any download is active or queued; the updater must not restart then."""
    return any(getattr(view, "state", "") in BUSY_STATES for view in views)


def _auto_update_worker(release, results, proxy_setting: str,
                        cancel: threading.Event, proxy_password: str = "") -> None:
    """Download a ready update off the Tk thread and marshal events onto ``results``.

    A module-level function so the thread target can never capture the window (and with it
    Tkinter): it talks to the UI only through the queue of tuples consumed by
    ``MainWindow._poll_update_result``.  Both proxy fields arrive as plain strings, captured by
    the caller on the Tk thread.
    """
    last_tick = 0.0

    def progress(done: int, total) -> None:
        nonlocal last_tick
        now = time.monotonic()
        finished = total is not None and done >= total
        if not finished and now - last_tick < AUTO_PROGRESS_INTERVAL_S:
            return
        last_tick = now
        results.put(("progress", done, total))

    try:
        handoff = update.prepare(release, proxy_setting=proxy_setting,
                                 proxy_password=proxy_password,
                                 progress=progress, cancel=cancel)
    except Exception as exc:  # noqa: BLE001 - surfaced on the Tk thread, never re-raised
        results.put(("error", exc))
        return
    results.put(("ready", handoff))


class _ApiAddCallback:
    """API-thread adapter that retains only the controller and default folder state."""

    def __init__(self, controller: DownloadController, default_folder: str) -> None:
        self._controller = controller
        self._lock = threading.Lock()
        self._default_folder = default_folder

    def set_default_folder(self, folder: str) -> None:
        with self._lock:
            self._default_folder = folder

    def __call__(self, url: str, filename: str | None, folder: str | None,
                 referer: str | None = None) -> None:
        with self._lock:
            default_folder = self._default_folder
        self._controller.add(url, folder=folder or default_folder,
                             filename=filename, referer=referer)


class MainWindow:
    """Owns the root window's widgets and the event pump."""

    def __init__(self, root: tk.Tk, controller: DownloadController,
                 settings: Settings) -> None:
        self.root = root
        self.controller = controller
        self.settings = settings
        self._live: dict[str, Progress] = {}
        self._views: dict[str, DownloadView] = {}
        self._category_filter = "all"
        self._closed = False
        self._refresh_id: str | None = None
        self._message = ""
        self._message_until = 0.0
        self._clipboard_seen = ""
        self._clipboard_busy = False
        self._clipboard_after_id: str | None = None
        self._api: LocalApi | None = None
        self._api_callback = _ApiAddCallback(controller, settings.default_folder)
        self._update_results: queue.SimpleQueue[object] = queue.SimpleQueue()
        self._update_poll_id: str | None = None
        # Automatic-update state: phase is idle | downloading | ready | deferred | installing.
        self._update_cancel = threading.Event()
        self._update_handoff: tuple | None = None
        self._update_version = ""
        self._update_phase = "idle"
        self._update_prompted = False
        self._update_deferred_shown = False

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
        self._report_pending_update_result()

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
        self.root.columnconfigure(0, weight=0)
        self.root.columnconfigure(1, weight=1)
        self._build_sidebar()
        self._build_toolbar()
        self._build_table()
        self._build_details()
        self._build_status_bar()
        self._configure_tags()
        self._update_buttons()

    def _build_sidebar(self) -> None:
        """Narrow category pane; it only filters the table and never commands the controller."""
        frame = ttk.LabelFrame(self.root, text=TEXT["sidebar_title"], padding=(6, 4))
        frame.grid(row=0, column=0, rowspan=4, sticky="ns", padx=(8, 0), pady=6)
        self.category_tree = ttk.Treeview(frame, columns=(), show="tree",
                                          selectmode="browse")
        self.category_tree.column("#0", width=self.theme.px(SIDEBAR_WIDTH),
                                  minwidth=self.theme.px(SIDEBAR_WIDTH // 2), stretch=False)
        self.category_tree.grid(row=0, column=0, sticky="ns")
        for key, text_key in CATEGORY_TEXT_KEYS.items():
            self.category_tree.insert(
                "", "end", iid=key,
                text=TEXT["category_count"].format(label=TEXT[text_key], count=0))
        self.category_tree.selection_set(self._category_filter)
        self.category_tree.bind("<<TreeviewSelect>>", self._on_category_select)

    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self.root, style="Toolbar.TFrame", padding=(8, 6))
        bar.grid(row=0, column=1, sticky="ew")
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
        frame.grid(row=1, column=1, sticky="nsew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        columns = tuple(column[0] for column in COLUMNS)
        self.tree = ttk.Treeview(frame, columns=columns, show="headings",
                                 selectmode="extended")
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
        self.tree.bind("<Control-a>", self._on_select_all)
        self.tree.bind("<Double-1>", self._on_double_click)

    def _build_details(self) -> None:
        frame = ttk.LabelFrame(self.root, text=TEXT["details_title"], padding=(10, 6))
        frame.grid(row=2, column=1, sticky="ew", padx=8, pady=(0, 6))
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
        label.grid(row=3, column=1, sticky="ew")

    def _configure_tags(self) -> None:
        for state, colour in tag_colors(self.settings.theme).items():
            self.tree.tag_configure(state, foreground=colour)

    # -- controller events (Tk thread) -------------------------------------

    def handle_event(self, event: Event) -> None:
        if self._closed:
            return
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
        """Reconcile the Treeview with the controller snapshot (structure + values).

        One ``controller.list()`` per refresh feeds the rows, the sidebar counts and the
        filter, so the numbers and the table can never disagree.
        """
        if self._closed:
            return
        views = self.controller.list()
        self._views = {view.id: view for view in views}
        self._update_category_counts(views)
        self._reconcile_rows()
        self._update_buttons()
        self._update_details()

    def _reconcile_rows(self) -> None:
        """Show exactly the rows that match the active category, in controller order."""
        visible = [view for view in self._views.values()
                   if self._matches_category(view.state)]
        visible_ids = {view.id for view in visible}
        for view in visible:
            values = self._row_values(view)
            if self.tree.exists(view.id):
                self.tree.item(view.id, values=values, tags=(view.state,))
            else:
                self.tree.insert("", "end", iid=view.id, values=values, tags=(view.state,))
        for iid in tuple(self.tree.get_children()):
            if iid not in visible_ids:
                self.tree.delete(iid)
        desired = tuple(view.id for view in visible)
        if tuple(self.tree.get_children()) != desired:
            for index, iid in enumerate(desired):
                self.tree.move(iid, "", index)
        # A filtered-out row is still a live download: only a row that left the controller
        # snapshot entirely may drop its progress sample.
        for iid in list(self._live):
            if iid not in self._views:
                self._live.pop(iid, None)

    def _update_category_counts(self, views: list[DownloadView]) -> None:
        for key, text_key in CATEGORY_TEXT_KEYS.items():
            count = sum(1 for view in views if self._matches_category(view.state, key))
            self.category_tree.item(
                key, text=TEXT["category_count"].format(label=TEXT[text_key], count=count))

    def _matches_category(self, state: str, category: str | None = None) -> bool:
        states = CATEGORY_STATES[category or self._category_filter]
        return not states or state in states

    def _on_category_select(self, _event: object = None) -> None:
        if self._closed:
            return
        selection = self.category_tree.selection()
        if not selection or selection[0] not in CATEGORY_STATES:
            return
        self._category_filter = selection[0]
        self._reconcile_rows()
        self._update_buttons()
        self._update_details()

    def _update_row(self, download_id: str) -> None:
        view = self._views.get(download_id)
        if view is None or not self.tree.exists(download_id):
            return
        self.tree.item(download_id, values=self._row_values(view))

    # -- selection / details ----------------------------------------------

    def _selected_id(self) -> str | None:
        selection = self.tree.selection()
        return selection[0] if selection else None

    def _selected_ids(self) -> list[str]:
        """Selected iids in tree (top-to-bottom) order."""
        selection = set(self.tree.selection())
        return [iid for iid in self.tree.get_children() if iid in selection]

    def _on_select(self, _event: object = None) -> None:
        if self._closed:
            return
        self._update_buttons()
        self._update_details()

    def _on_select_all(self, _event: object = None) -> str:
        """Ctrl+A: select every row currently visible, not the hidden ones."""
        if not self._closed:
            self.tree.selection_set(self.tree.get_children())
        return "break"

    def _update_buttons(self) -> None:
        if self._closed:
            return
        selected = [self._views[iid] for iid in self._selected_ids()
                    if iid in self._views]
        can_pause = any(view.state in ("active", "queued") for view in selected)
        can_resume = any(view.state in ("paused", "failed", "canceled")
                         for view in selected)
        self.buttons["toolbar_pause"].state(["!disabled"] if can_pause else ["disabled"])
        self.buttons["toolbar_resume"].state(["!disabled"] if can_resume else ["disabled"])
        self.buttons["toolbar_remove"].state(["!disabled"] if selected else ["disabled"])

    def _update_details(self) -> None:
        if self._closed:
            return
        selected = self._selected_ids()
        if len(selected) > 1:
            self._show_multi_details(selected)
            return
        download_id = selected[0] if selected else None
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

    def _show_multi_details(self, selected: list[str]) -> None:
        """Aggregate hint for a batch selection; the single-row fields go blank."""
        views = [self._views[iid] for iid in selected if iid in self._views]
        known_sizes = [view.size for view in views if view.size is not None]
        total: int | None = sum(known_sizes) if known_sizes else None
        speed = 0.0
        for view in views:
            if view.state != "active":
                # A paused or failed row keeps its last sample; summing it would report
                # a speed the status bar (active rows only) never shows.
                continue
            live = self._live.get(view.id)
            if live is not None:
                speed += max(0.0, live.speed)
        self._detail_hint.configure(text=TEXT["details_multi"].format(
            count=len(views), size=presenters.format_size(total),
            speed=presenters.format_speed(speed)))
        for variable in self._detail_vars.values():
            variable.set(TEXT["not_available"])
        self._progress_var.set(0.0)

    # -- status bar --------------------------------------------------------

    def _show_message(self, message: str) -> None:
        self._message = message
        self._message_until = time.monotonic() + MESSAGE_SECONDS

    def _update_status(self) -> None:
        if self._closed:
            return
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
        try:
            self._follow_system_theme()
            self._check_clipboard()
            self._sync_rows()
            self._update_details()
            self._update_status()
        finally:
            # An auto-mode install deferred behind a busy queue retries on every tick.
            if self.settings.auto_update == "auto":
                try:
                    self._try_auto_install()
                except Exception:  # noqa: BLE001 - a failed retry must not freeze the table
                    pass
            # Re-arm even if a refresh raised, so one bad tick never freezes the table.
            self._schedule_refresh()

    def _start_local_api(self) -> None:
        """Serve the browser extension on 127.0.0.1 when the user has it enabled."""
        self.settings = ensure_api_token(self.settings)
        if not self.settings.browser_api:
            return
        self._api_callback.set_default_folder(self.settings.default_folder)
        self._api = LocalApi(self.settings.api_token, on_add=self._api_callback,
                             port=self.settings.api_port)
        if not self._api.start():
            self._show_message(TEXT["api_port_busy"].format(port=self.settings.api_port))
            self._api = None

    def _check_updates_on_start(self) -> None:
        """One quiet check at launch; a newer release then downloads automatically."""
        results = self._update_results
        # Captured here, on the Tk thread: the worker below must not hold the window (or read
        # settings) while it runs, and the check itself needs the proxy to reach GitHub at all.
        proxy_setting = self.settings.proxy
        proxy_password = self.settings.proxy_password

        def worker() -> None:
            try:
                from amdownloader.app import update as update_mod

                release = update_mod.check(timeout=6.0, proxy_setting=proxy_setting,
                                           proxy_password=proxy_password)
            except Exception as exc:  # pragma: no cover - offline is normal
                results.put(("error", exc))
                return
            if release and release.is_newer:
                results.put(("release", release))

        threading.Thread(target=worker, name="amdl-update-startup", daemon=True).start()
        self._schedule_update_poll()

    def _schedule_update_poll(self) -> None:
        if not self._closed:
            self._update_poll_id = self.root.after(100, self._poll_update_result)

    def _poll_update_result(self) -> None:
        """Move update-worker events onto the Tk thread; workers never touch Tk themselves."""
        self._update_poll_id = None
        if self._closed:
            return
        try:
            for _ in range(16):
                try:
                    event = self._update_results.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_update_event(event)
                except Exception:  # noqa: BLE001 - one bad event must not kill the pump
                    pass
        finally:
            self._schedule_update_poll()

    def _handle_update_event(self, event) -> None:
        """Dispatch one queued auto-update event. Runs on the Tk thread only."""
        if not isinstance(event, tuple) or not event:
            return
        kind = event[0]
        if kind == "release":
            release = event[1]
            self._show_message(TEXT["update_available"].format(version=release.version)
                               + "  " + TEXT["toolbar_update"])
            self._maybe_start_auto_download(release)
        elif kind == "progress":
            self._show_auto_progress(event[1], event[2])
        elif kind == "ready":
            self._auto_update_ready(event[1])
        elif kind == "error":
            self._auto_update_failed(event[1])

    def _maybe_start_auto_download(self, release) -> None:
        """Begin the background asset download unless one is already running."""
        if self._update_phase != "idle" or self._update_cancel.is_set():
            return
        url = getattr(release, "portable_url" if update.is_portable() else "setup_url", None)
        if not url:
            return  # this release carries no artifact for how we are running
        self._update_version = release.version
        self._update_phase = "downloading"
        threading.Thread(
            target=_auto_update_worker,
            args=(release, self._update_results, self.settings.proxy, self._update_cancel),
            kwargs={"proxy_password": self.settings.proxy_password},
            name=AUTO_UPDATE_THREAD, daemon=True).start()

    def _show_auto_progress(self, done: int, total) -> None:
        version = self._update_version
        if not total:
            self._show_message(TEXT["update_auto_progress"].format(
                version=version, percent="0.0",
                done=presenters.format_size(done), total=TEXT["not_available"]))
            return
        self._show_message(TEXT["update_auto_progress"].format(
            version=version, percent=f"{presenters.percent_value(done, total):.1f}",
            done=presenters.format_size(done), total=presenters.format_size(total)))

    def _auto_update_ready(self, handoff: tuple) -> None:
        self._update_handoff = handoff
        self._update_phase = "ready"
        if self.settings.auto_update == "auto":
            self._try_auto_install()
        else:
            self._offer_restart()

    def _auto_update_failed(self, exc: Exception) -> None:
        if self._update_phase == "downloading":
            self._update_phase = "failed"
            self._show_message(TEXT["update_auto_failed"].format(message=headline_for(exc)))

    def _try_auto_install(self) -> None:
        """Install the ready update automatically, but never over a busy queue."""
        if self._update_phase not in ("ready", "deferred") or self._update_handoff is None:
            return
        if queue_is_busy(self.controller.list()):
            self._update_phase = "deferred"
            if not self._update_deferred_shown:
                self._update_deferred_shown = True
                self._show_message(TEXT["update_deferred"])
            return
        self._perform_restart()

    def _offer_restart(self) -> None:
        """Ask mode: one restart prompt per ready update, never repeated."""
        if self._update_prompted or self._update_phase != "ready":
            return
        self._update_prompted = True
        if self._prompt_restart():
            self._perform_restart()

    def _prompt_restart(self) -> bool:
        """Modal one-shot restart question; closing the window counts as Later."""
        if self._closed:
            return False
        answer = {"value": False}
        dialog = tk.Toplevel(self.root)
        dialog.title(TEXT["app_title"])
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=14)
        ttk.Label(body, wraplength=self.theme.px(340), justify="left",
                  text=TEXT["update_ready_restart"].format(
                      version=self._update_version)).grid(row=0, column=0, columnspan=2)
        buttons = ttk.Frame(body)
        buttons.grid(row=1, column=0, columnspan=2, pady=(12, 0))

        def choose(value: bool) -> None:
            answer["value"] = value
            dialog.destroy()

        ttk.Button(buttons, text=TEXT["update_restart_now"],
                   command=lambda: choose(True)).grid(row=0, column=0, padx=6)
        ttk.Button(buttons, text=TEXT["update_restart_later"],
                   command=lambda: choose(False)).grid(row=0, column=1, padx=6)
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose(False))
        dialog.bind("<Escape>", lambda event: choose(False))
        dialog.grab_set()
        self.root.wait_window(dialog)
        return answer["value"]

    def _perform_restart(self) -> None:
        """Hand off to the swap script, record the marker, and let the app close."""
        if self._update_handoff is None:  # pragma: no cover - defensive
            return
        portable, downloaded, target = self._update_handoff
        try:
            update.launch_swap(portable, downloaded, target)
        except Exception as exc:  # swap script or process spawn failed
            self._update_phase = "ready"
            self._show_message(TEXT["update_auto_failed"].format(message=headline_for(exc)))
            return
        self._update_phase = "installing"
        update.note_pending_update(self._update_version)
        self.close()

    def _report_pending_update_result(self) -> None:
        """Tell the user the outcome of the update hand-off noted before the last restart."""
        try:
            marker = update.consume_pending_update()
        except Exception:  # pragma: no cover - marker store must never break startup
            marker = None
        if not isinstance(marker, dict):
            return
        version = str(marker.get("version") or "")
        if not version:
            return
        if update.is_newer(version, __version__):
            self._show_message(TEXT["update_rollback_failed"].format(
                version=version, log=str(update.update_log_path())))
        else:
            self._show_message(TEXT["update_updated"].format(version=version))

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
        self._clipboard_after_id = self.root.after(
            10, lambda: self._offer_clipboard(url))

    def _offer_clipboard(self, url: str) -> None:
        self._clipboard_after_id = None
        if self._closed:
            return
        try:
            self._on_add(initial_url=url)
        finally:
            self._clipboard_busy = False

    # -- toolbar actions ---------------------------------------------------

    def _on_add(self, initial_url: str = "") -> None:
        dialog = AddDialog(self.root, default_folder=self.settings.default_folder,
                           max_conns=self.settings.max_conns, initial_url=initial_url)
        self.root.wait_window(dialog.window)
        if self._closed:
            return
        if dialog.result is None:
            return
        try:
            self.controller.add(**dialog.result)
        except ValueError as exc:
            messagebox.showerror(TEXT["error_title"],
                                 TEXT["add_rejected"].format(message=exc), parent=self.root)

    def _on_pause(self) -> None:
        self._apply_to_selection("pause", ("active", "queued"), "toolbar_pause")

    def _on_resume(self) -> None:
        self._apply_to_selection("resume", ("paused", "failed", "canceled"),
                                 "toolbar_resume")

    def _on_remove(self) -> None:
        selected = self._selected_ids()
        if len(selected) > 1:
            if not messagebox.askyesno(
                    TEXT["error_title"],
                    TEXT["remove_batch_confirm"].format(count=len(selected)),
                    parent=self.root):
                return
        self._apply_to_selection("remove", None, "toolbar_remove")

    def _apply_to_selection(self, command: str, states: tuple[str, ...] | None,
                            action_key: str) -> None:
        """Send one controller command per selected row; one rejection never aborts the rest.

        The controller API is per-id, so a batch is a plain loop on the Tk thread: every call
        only enqueues, which cannot block.  Rows whose state does not accept the command are
        skipped rather than queued as a no-op.
        """
        for download_id in self._selected_ids():
            view = self._views.get(download_id)
            if view is None or (states is not None and view.state not in states):
                continue
            try:
                getattr(self.controller, command)(download_id)
            except Exception as exc:  # surfaced, then the remaining ids still run
                self._show_message(TEXT["batch_rejected"].format(
                    action=TEXT[action_key], message=exc))

    def _on_update(self) -> None:
        dialog = UpdateDialog(self.root, on_install=self.close,
                              proxy_setting=self.settings.proxy,
                              proxy_password=self.settings.proxy_password)
        self.root.wait_window(dialog.window)
        if self._closed:
            return

    def _on_about(self) -> None:
        dialog = AboutDialog(self.root)
        self.root.wait_window(dialog.window)
        if self._closed:
            return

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
        if self._closed:
            return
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
        self._api_callback.set_default_folder(self.settings.default_folder)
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
        # Use the row under the cursor, not selection()[0] (selection order): under a
        # multi-selection those can differ and open the neighbour's folder.
        row = self.tree.identify_row(event.y)
        download_id = row if row else self._selected_id()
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

    def _drain_root_timers(self, first_error: Exception | None) -> Exception | None:
        """Cancel root-owned Tcl timers, retrying snapshots to a bounded fixed point."""
        for _ in range(10):
            try:
                pending_ids = self.root.tk.splitlist(self.root.tk.call("after", "info"))
            except tk.TclError:
                return first_error
            if not pending_ids:
                return first_error
            for callback_id in pending_ids:
                try:
                    self.root.after_cancel(callback_id)
                except tk.TclError:
                    # The timer may have fired since the snapshot; resnapshot below.
                    continue
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        return first_error

    def close(self) -> None:
        """Stop the pump, close the controller (bounded join) and destroy the window."""
        if self._closed:
            return
        self._closed = True
        self._update_cancel.set()  # stop a background auto-update download with the window
        first_error: Exception | None = None

        def attempt(action) -> None:
            nonlocal first_error
            try:
                action()
            except Exception as exc:
                if first_error is None:
                    first_error = exc

        attempt(self.pump.stop)
        # stop() can fail before Tcl removes its timer; retry through the root, while
        # EventPump's stopped guard makes any callback that survives inert.
        pump_callback_id = self.pump._after_id
        self.pump._after_id = None
        if pump_callback_id is not None:
            attempt(lambda: self.root.after_cancel(pump_callback_id))
        if self._api is not None:
            api, self._api = self._api, None
            attempt(api.stop)
        for attr in ("_refresh_id", "_update_poll_id", "_clipboard_after_id"):
            callback_id = getattr(self, attr)
            setattr(self, attr, None)
            if callback_id is not None:
                attempt(lambda callback_id=callback_id: self.root.after_cancel(callback_id))
        # Dialogs and other root-owned UI code may schedule timers we do not track. Tcl
        # keeps those scripts alive after their widgets are gone, so drain the interpreter
        # before destroy removes the registered Python commands.
        first_error = self._drain_root_timers(first_error)
        # Drop Tcl-backed variables on the Tk thread before a potentially blocking
        # controller shutdown can leave their final references to a worker thread.
        self._detail_vars.clear()
        self._progress_var = None
        self._status_var = None
        attempt(lambda: self.controller.close(timeout=5.0))
        # Controller shutdown may trigger Tcl callbacks/cleanup; drain at the final
        # destruction boundary as well, after every other cleanup action.
        first_error = self._drain_root_timers(first_error)
        try:
            self.root.destroy()
        except tk.TclError:  # pragma: no cover - already destroyed
            pass
        except Exception as exc:
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error


__all__ = ["MainWindow"]
