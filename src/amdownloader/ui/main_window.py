"""The main window: toolbar, download table, details pane and status bar.

The widget tree is pure presentation.  Everything that can block (network, SQLite) runs
in :class:`~amdownloader.app.controller.DownloadController` threads; this file only reads
the controller's in-memory snapshot and consumes events on the Tk thread.
"""

from __future__ import annotations

import ctypes
import os
import queue
import re
import threading
import time
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import messagebox, ttk

try:  # Windows-only; a headless or non-nt run must still import cleanly.
    import winsound
except ImportError:  # pragma: no cover - exercised only off Windows
    winsound = None

from amdownloader import __version__
from amdownloader.app import update
from amdownloader.app.controller import (MAX_BATCH, STATE_REMOVED, AddResult,
                                         DownloadController, DownloadView)
from amdownloader.app.events import Event, Failed, Finished, LogLine, Progress, StateChanged
from amdownloader.app.settings import (Settings, _normalize_geometry, ensure_api_token,
                                       save_settings)
from amdownloader.app.local_api import LocalApi
from amdownloader.app.startup import set_enabled as set_start_with_windows
from amdownloader.ui import presenters
from amdownloader.ui.add_dialog import AddDialog
from amdownloader.ui.about_dialog import AboutDialog
from amdownloader.ui.pump import EventPump
from amdownloader.ui.remove_dialog import RemoveDialog, summarise_targets
from amdownloader.ui.settings_dialog import SettingsDialog
from amdownloader.ui.update_dialog import UpdateDialog, headline_for
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import apply_theme, resolve_mode, tag_colors
from amdownloader.ui.tray import TrayIcon
from amdownloader.util.hashutil import sha256_file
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
#: Shape accepted when applying a stored geometry: ``WIDTHxHEIGHT`` with optional Tk offsets.
#: Deliberately stricter than :func:`_normalize_geometry` (single-sign, 1-4 digit offsets): a
#: value that passes normalisation but not this is treated as "no usable position" and falls
#: back to the computed default, so a hand-edited geometry can never hide the window.
_GEOMETRY_APPLY = re.compile(
    r"^(\d{1,4})x(\d{1,4})(?:([+-])(\d{1,4}))?(?:([+-])(\d{1,4}))?$")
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
#: Name of the off-thread SHA-256 computation started by Copy SHA-256.
SHA_COPY_THREAD = "amdl-sha-copy"
#: Minimum seconds between two auto-update progress messages on the Tk thread.
AUTO_PROGRESS_INTERVAL_S = 0.25
#: Download states that must never be interrupted by an automatic app restart.
BUSY_STATES = ("active", "queued")


def queue_is_busy(views) -> bool:
    """True while any download is active or queued; the updater must not restart then."""
    return any(getattr(view, "state", "") in BUSY_STATES for view in views)


#: Actions offered by the row context menu, in menu order; separators precede ``retry``
#: and ``open_file``.
MENU_ACTIONS: tuple[str, ...] = ("start_now", "move_up", "move_down", "retry", "show_error",
                                 "open_file", "remove", "clear_completed")
#: Context-menu entries grouped by separator (built in this order).
MENU_GROUPS: tuple[tuple[str, ...], ...] = (
    ("start_now", "move_up", "move_down"),
    ("retry", "show_error"),
    ("open_file", "remove", "clear_completed"),
)


def _menu_state(action: str, view: DownloadView | None) -> bool:
    """Pure enable/disable rule for one context-menu action on one snapshot row.

    Kept free of Tk so tests pin the whole truth table directly.  An action that this
    returns ``False`` for is greyed out in the menu, and :meth:`MainWindow._run_menu_action`
    refuses it again, so a disabled item can never act even if Tk fired its command.
    ``clear_completed`` follows the clicked row (it is only offered on a completed row)
    even though the action itself clears every completed download in the list.
    """
    if view is None:
        return False
    if action == "start_now":
        return view.state in ("queued", "paused")
    if action in ("move_up", "move_down"):
        return view.state == "queued"
    if action == "retry":
        return view.state in ("failed", "canceled")
    if action == "show_error":
        return bool(view.error)
    if action == "open_file":
        return view.state == "complete" and bool(view.path) and os.path.isfile(view.path)
    if action == "remove":
        return True
    if action == "clear_completed":
        return view.state == "complete"
    return False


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


def _sha256_copy_worker(path: str, results: "queue.SimpleQueue[tuple[str, str]]") -> None:
    """Hash a finished file off the Tk thread and post the outcome to ``results``.

    Module-level like :func:`_auto_update_worker`: the thread target can never capture the
    window (and with it Tkinter).  Hashing a multi-gigabyte file is slow, so the button does
    its work here; the clipboard calls happen back on the Tk thread in
    ``MainWindow._poll_sha_result``.  ``sha256_file`` is looked up at call time (module
    global) so tests can patch ``amdownloader.ui.main_window.sha256_file``.
    """
    try:
        digest = sha256_file(path)
    except Exception as exc:  # noqa: BLE001 - surfaced on the Tk thread, never re-raised
        results.put(("error", f"{type(exc).__name__}: {exc}"))
        return
    results.put(("ok", digest))


# -- completion notification: sound + balloon (Windows, best-effort, never raises) -----------

def _beep_finish() -> None:
    """Play the Windows "information" sound. Guarded by platform and try/except so a windowed
    PyInstaller build whose sound subsystem is unavailable can never crash the Tk thread."""
    if os.name != "nt" or winsound is None:
        return
    try:
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:  # noqa: BLE001 - no sound is strictly better than a crash
        pass


# When :class:`~amdownloader.ui.tray.TrayIcon` is available it owns a persistent notify icon, and
# completion balloons are posted to that icon via ``_tray.show_balloon`` (the reliable path, since a
# message-only window with no persistent icon often fails to surface a balloon on modern Windows).
# The transient, hidden message-only window (HWND_MESSAGE) below is the FALLBACK used only when the
# tray could not be created (non-Windows, or ``NIM_ADD`` refused): it owns the balloon for its brief
# display window and is torn down on the worker thread that created it.
_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0x0, 0x1, 0x2
_NIF_MESSAGE, _NIF_ICON, _NIF_TIP, _NIF_INFO = 0x1, 0x2, 0x4, 0x10
_NIIF_INFO = 0x1
_WM_USER = 0x0400
_WM_CLOSE, _WM_DESTROY, _WM_TIMER = 0x0010, 0x0002, 0x0113
_IDI_APPLICATION = 32512
_BALLOON_MS = 8000
_HWND_MESSAGE = -3  # HWND_MESSAGE: parent for a message-only window


class _NotifyIconDataW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("hWnd", ctypes.c_void_p),
        ("uID", ctypes.c_uint32),
        ("uFlags", ctypes.c_uint32),
        ("uCallbackMessage", ctypes.c_uint32),
        ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", ctypes.c_uint32),
        ("dwStateMask", ctypes.c_uint32),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeout", ctypes.c_uint32),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", ctypes.c_uint32),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", ctypes.c_void_p),
    ]


class _WndClassExW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("style", ctypes.c_uint32),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int32),
        ("cbWndExtra", ctypes.c_int32),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", ctypes.c_void_p),
    ]


_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint32,
                              ctypes.c_size_t, ctypes.c_size_t)


def _balloon_thread(title: str, text: str) -> None:
    """Create a hidden message-only window, post the balloon, pump messages, tear it down.

    Runs on its own daemon thread so the Tk thread is never blocked by the Win32 message loop.
    Every Win32 call is inside the outer try/except; a platform where any of this is unavailable
    simply shows no balloon (the beep still plays), which is honest degradation, not a fake success.
    """
    try:
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                          ctypes.c_size_t, ctypes.c_size_t]
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.LoadIconW.restype = ctypes.c_void_p
        user32.PostQuitMessage.argtypes = [ctypes.c_int32]
        shell32.Shell_NotifyIconW.restype = ctypes.c_int32
        shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint32,
                                             ctypes.POINTER(_NotifyIconDataW)]
        running = [True]

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == _WM_TIMER:
                user32.KillTimer(hwnd, 1)
                user32.DestroyWindow(hwnd)
            elif msg == _WM_CLOSE:
                user32.DestroyWindow(hwnd)
            elif msg == _WM_DESTROY:
                user32.PostQuitMessage(0)
                running[0] = False
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        callback = _WNDPROC(wnd_proc)  # kept alive for the whole loop
        instance = ctypes.windll.kernel32.GetModuleHandleW(None)
        cls = _WndClassExW()
        cls.cbSize = ctypes.sizeof(cls)
        cls.lpfnWndProc = ctypes.cast(callback, ctypes.c_void_p)
        cls.hInstance = instance
        cls.lpszClassName = "AMDLBalloonWnd"
        if not user32.RegisterClassExW(ctypes.byref(cls)):
            return
        try:
            hwnd = user32.CreateWindowExW(
                0, cls.lpszClassName, "AMDL", 0, 0, 0, 0, 0,
                _HWND_MESSAGE, 0, instance, None)
            if not hwnd:
                return
            icon = user32.LoadIconW(None, ctypes.c_wchar_p(_IDI_APPLICATION))
            nid = _NotifyIconDataW()
            nid.cbSize = ctypes.sizeof(nid)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
            nid.uCallbackMessage = _WM_USER
            nid.hIcon = icon or None
            nid.szTip = "AM Downloader"
            shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid))
            nid.uFlags = _NIF_INFO
            nid.dwInfoFlags = _NIIF_INFO
            nid.uTimeout = _BALLOON_MS
            nid.szInfoTitle = (title or "")[:63]
            nid.szInfo = (text or "")[:255]
            shell32.Shell_NotifyIconW(_NIM_MODIFY, ctypes.byref(nid))
            user32.SetTimer(hwnd, 1, _BALLOON_MS, None)
            from ctypes import wintypes
            message = wintypes.MSG()
            wparam = wintypes.WPARAM(0)
            lparam = wintypes.LPARAM(0)
            while running[0]:
                got = user32.PeekMessageW(ctypes.byref(message), 0, 0, 0, 1)  # PM_REMOVE
                if not got:
                    time.sleep(0.05)
                    continue
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
            shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
        finally:
            user32.UnregisterClassW(cls.lpszClassName, instance)
    except Exception:  # noqa: BLE001 - a missing/odd tray is never worth a crash
        return


def _show_balloon_on_thread(title: str, text: str) -> None:
    if os.name != "nt":
        return
    threading.Thread(target=_balloon_thread, args=(title, text),
                     name="amdl-balloon", daemon=True).start()


def _perform_queue_action(action: str) -> None:
    """Run the machine action the queue-finish setting opted into. Windows-only, best-effort."""
    if os.name != "nt":
        return
    try:
        if action == "sleep":
            ctypes.windll.powrprof.SetSuspendState(0, 1, 0)
        elif action == "shutdown":
            os.system("shutdown /s /t 30")  # 30 s grace so a misclick is still abortable
    except Exception:  # noqa: BLE001 - never let a refused power action reach the Tk thread
        pass


# -- end completion notification helpers ------------------------------------------------------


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
                 settings: Settings, tray=None) -> None:
        self.root = root
        self.controller = controller
        self.settings = settings
        # A persistent notification-area icon, injected as a fake in tests and on non-Windows,
        # so the window's tray wiring can be exercised without ever adding a real icon.
        self._tray = tray if tray is not None else TrayIcon(
            tip=TEXT["app_title"], menu_show=TEXT["tray_show"], menu_quit=TEXT["tray_quit"])
        self._tray_started = False
        self._tray_poll_id: str | None = None
        self._live: dict[str, Progress] = {}
        self._views: dict[str, DownloadView] = {}
        self._category_filter = "all"
        # Click-to-sort state: the active column (None = controller order) and its direction.
        # The pure sort tuple lives in presenters.sort_key; direction is applied by the caller.
        self._sort_column: str | None = None
        self._sort_desc = False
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
        # Copy SHA-256: results from the hash worker, its poll timer, and a busy guard
        # (one in-flight computation at a time; the button stays disabled while it runs).
        self._sha_results: queue.SimpleQueue[tuple[str, str]] = queue.SimpleQueue()
        self._sha_poll_id: str | None = None
        self._sha_copy_busy = False
        # Automatic-update state: phase is idle | downloading | ready | deferred | installing.
        self._update_cancel = threading.Event()
        self._update_handoff: tuple | None = None
        self._update_version = ""
        self._update_phase = "idle"
        self._update_prompted = False
        self._update_deferred_shown = False
        # Guards so the queue-finish action fires only on a busy->idle transition
        # (never for a queue that starts empty), and at most once per run.
        self._queue_had_work = False
        self._queue_action_done = False
        # Row the context menu was opened for (Tk thread only).
        self._menu_row: str | None = None

        self.root.title(TEXT["app_title"])
        self.root.minsize(MIN_WIDTH, MIN_HEIGHT)
        # Best-effort window (titlebar) icon from the source-tree asset.  A frozen build has no
        # assets/ directory next to the module (the executable's embedded icon carries the tray
        # instead), so a missing file or an unsupported call is simply ignored.
        try:
            _window_icon = Path(__file__).resolve().parents[3] / "assets" / "amdl.ico"
            if _window_icon.is_file():
                self.root.iconbitmap(str(_window_icon))
        except (tk.TclError, OSError):  # pragma: no cover - cosmetic only
            pass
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

        # Start the persistent tray icon and poll it on the Tk thread.  The 120 ms tick is
        # deliberately faster than REFRESH_MS: a tray click should feel instant.  A tray that
        # failed to start leaves _tray_started False and the poll simply finds no events.
        self._tray_started = self._tray.start()
        self._tray_poll_id = self.root.after(120, self._poll_tray)

    # -- construction ------------------------------------------------------

    def _apply_geometry(self) -> None:
        """Restore a saved geometry when it is safe, otherwise size from the base dimensions.

        A stored ``WIDTHxHEIGHT[+X+Y]`` is used only when :func:`_normalize_geometry` accepts its
        shape, it meets the window minimums, and (when a position is present) that position is
        still reachable on a screen; otherwise the computed default is applied, so neither a
        hand-edited config nor a monitor that has since been unplugged can make the window
        unopenable or invisible.
        """
        stored = _normalize_geometry(self.settings.window_geometry)
        match = _GEOMETRY_APPLY.match(stored) if stored else None
        if match is not None:
            width = int(match.group(1))
            height = int(match.group(2))
            if width >= MIN_WIDTH and height >= MIN_HEIGHT and self._geometry_on_screen(match):
                try:
                    self.root.geometry(stored)
                    return
                except tk.TclError:  # pragma: no cover - Tk rejected it after all
                    pass
        width = self.theme.px(BASE_WIDTH)
        height = self.theme.px(BASE_HEIGHT)
        screen_width = 0
        screen_height = 0
        try:
            screen_width = self.root.winfo_screenwidth()
            screen_height = self.root.winfo_screenheight()
            width = min(width, max(MIN_WIDTH, int(screen_width * 0.9)))
            height = min(height, max(MIN_HEIGHT, screen_height - self.theme.px(120)))
        except tk.TclError:  # pragma: no cover - headless Tk
            pass
        width = max(MIN_WIDTH, width)
        height = max(MIN_HEIGHT, height)
        # Give the fallback an explicit on-screen position, centred on the primary screen and never
        # negative. A size-only request lets the window manager pick where the window lands, which
        # is exactly how a fallback launch could end up unreachable; a fixed reachable spot removes
        # that. The stored-geometry path above is unchanged (it already validates shape, minimums
        # and on-screen reachability).
        left = max(0, (screen_width - width) // 2) if screen_width > 0 else 0
        top = max(0, (screen_height - height) // 2) if screen_height > 0 else 0
        self.root.geometry(f"{width}x{height}+{left}+{top}")

    def _geometry_on_screen(self, match: "re.Match") -> bool:
        """True when the geometry's position is still reachable on the reported screen.

        With no position part the size alone is always usable.  An edge-anchored offset (a
        leading ``-``) is measured from that edge by Tk and cannot land off-screen.  An absolute
        ``+`` offset must have its top-left corner inside the primary screen, so a position
        saved on a monitor that is no longer present falls back to the default size instead of
        hiding the window off the edge.
        """
        xsign, xval, ysign, yval = (match.group(3), match.group(4),
                                    match.group(5), match.group(6))
        if xval is None and yval is None:
            return True
        try:
            screen_width = self.root.winfo_screenwidth()
            screen_height = self.root.winfo_screenheight()
        except tk.TclError:  # pragma: no cover - headless Tk
            return False
        if xval is not None and xsign != "-" and not (0 <= int(xval) <= screen_width):
            return False
        if yval is not None and ysign != "-" and not (0 <= int(yval) <= screen_height):
            return False
        return True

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
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)

        # Filter bar (feature: filter downloads).  It sits above the table in the same frame and
        # only re-filters the in-memory snapshot via _reconcile_rows; a keystroke never calls
        # controller.list().  The clear button empties the entry and re-reconciles.
        filter_bar = ttk.Frame(frame)
        filter_bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(filter_bar, text=TEXT["filter_label"]).grid(row=0, column=0, sticky="w",
                                                              padx=(0, 6))
        self._filter_text = tk.StringVar(master=self.root)
        self.filter_entry = ttk.Entry(filter_bar, textvariable=self._filter_text, width=32)
        self.filter_entry.grid(row=0, column=1, sticky="w")
        self.filter_entry.bind("<KeyRelease>", self._on_filter_change)
        self.filter_entry.bind("<Escape>", lambda _e: self._on_filter_clear())
        self._filter_clear_button = ttk.Button(filter_bar, text=TEXT["filter_clear"],
                                               width=8, command=self._on_filter_clear)
        self._filter_clear_button.grid(row=0, column=2, sticky="w", padx=(6, 0))

        columns = tuple(column[0] for column in COLUMNS)
        self.tree = ttk.Treeview(frame, columns=columns, show="headings",
                                 selectmode="extended")
        for name, heading_key, width, stretch in COLUMNS:
            self.tree.heading(name, text=TEXT[heading_key], anchor="w",
                              command=lambda chosen=name: self._on_sort(chosen))
            self.tree.column(name, width=self.theme.px(width), minwidth=self.theme.px(width // 2),
                             anchor="w", stretch=stretch)
        self.tree.grid(row=1, column=0, sticky="nsew")

        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.grid(row=1, column=1, sticky="ns")

        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(xscrollcommand=xscroll.set)
        xscroll.grid(row=2, column=0, sticky="ew")

        # One-line empty state, shown only when the active filter hides every row.  It lives in
        # its own grid row and is grid_forget()'d while any row is visible, so it is cheap.
        self._empty_label = ttk.Label(frame, text=TEXT["filter_no_match"], anchor="w")
        self._empty_label.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self._empty_label.grid_remove()

        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Control-a>", self._on_select_all)
        self.tree.bind("<Double-1>", self._on_double_click)

        # Row context menu: queue control, failure inspection, opening the finished file
        # and removal, enabled per the pure _menu_state rule so impossible actions are
        # greyed and inert.
        self._row_menu = tk.Menu(self.tree, tearoff=0)
        self._menu_indices: dict[str, int] = {}
        index = 0
        for group_index, group in enumerate(MENU_GROUPS):
            if group_index:
                self._row_menu.add_separator()
                index += 1
            for action in group:
                self._menu_indices[action] = index
                self._row_menu.add_command(
                    label=TEXT[f"action_{action}"],
                    command=lambda chosen=action: self._run_menu_action(chosen))
                index += 1
        self.tree.bind("<Button-3>", self._on_right_click)
        # <Delete> removes the current selection through the same confirm dialog as the
        # context menu; the tree owns the key while it has focus.
        self.tree.bind("<Delete>", self._on_delete_key)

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
            "sha256": tk.StringVar(master=self.root),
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

        # Expected checksum row (feature: checksum verification).  The pane shows the
        # truncated digest - 64 hex characters do not fit a label.  There is no tooltip
        # mechanism in this UI, and Copy SHA-256 is strictly better for a human anyway.
        ttk.Label(frame, text=TEXT["details_sha"]).grid(row=5, column=0, sticky="w",
                                                        padx=(0, 4))
        ttk.Label(frame, textvariable=self._detail_vars["sha256"]).grid(
            row=5, column=1, sticky="w", padx=(0, 18))
        self._sha_copy_button = ttk.Button(frame, text=TEXT["details_sha_copy"],
                                           command=self._copy_sha256)
        self._sha_copy_button.grid(row=5, column=2, columnspan=2, sticky="w")
        self._sha_copy_button.state(["disabled"])

        ttk.Label(frame, text=TEXT["details_error"]).grid(row=6, column=0, sticky="w",
                                                          padx=(0, 4))
        ttk.Label(frame, textvariable=self._detail_vars["error"]).grid(
            row=6, column=1, columnspan=3, sticky="w")

        self._progress_var = tk.DoubleVar(master=self.root, value=0.0)
        self.progressbar = ttk.Progressbar(
            frame, orient="horizontal", mode="determinate", maximum=100.0,
            variable=self._progress_var, style="Progressbar.Horizontal.TProgressbar")
        self.progressbar.grid(row=7, column=0, columnspan=4, sticky="ew", pady=(6, 0))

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
            self._notify_finished(event)
            self._sync_rows()
        elif isinstance(event, Failed):
            self._show_message(TEXT["status_failed"].format(message=event.message))
            self._notify_failed(event)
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

    # -- completion notifications --------------------------------------------

    def _notify_finished(self, event: Finished) -> None:
        """Sound + balloon for a finished download (best effort).

        The persistent tray icon is the reliable balloon host; the transient message-only path
        is used only when the tray could not be created (its ``show_balloon`` returns False).
        """
        if not getattr(self.settings, "notify_on_finish", True):
            return
        name = presenters.name_label(event.path)
        size = presenters.format_size(event.size)
        _beep_finish()
        title = TEXT["notify_finished_title"]
        body = TEXT["notify_finished"].format(name=name, size=size)
        if not self._tray.show_balloon(title, body):
            _show_balloon_on_thread(title, body)

    def _notify_failed(self, event: Failed) -> None:
        """Sound + balloon for a failed download (best effort).  Tray first, message window next."""
        if not getattr(self.settings, "notify_on_finish", True):
            return
        _beep_finish()
        title = TEXT["notify_failed_title"]
        body = TEXT["notify_failed"].format(message=event.message)
        if not self._tray.show_balloon(title, body):
            _show_balloon_on_thread(title, body)

    # -- queue-finish action -------------------------------------------------

    def _maybe_queue_action(self) -> None:
        """Fire the chosen queue-finish action once, when work goes busy->idle."""
        action = getattr(self.settings, "on_queue_finish", "nothing")
        if action == "nothing" or self._queue_action_done:
            return
        # The queue action is a convenience: never let it break the UI tick. Bail out if the
        # controller has no readable snapshot (test doubles) or the read raises mid-shutdown.
        lister = getattr(self.controller, "list", None)
        if not callable(lister):
            return
        try:
            views = lister()
        except Exception:  # pragma: no cover - controller shutting down
            return
        if queue_is_busy(views):
            self._queue_had_work = True
            return
        if not self._queue_had_work:
            return
        self._queue_action_done = True
        note_key = ("queue_action_shutdown_note" if action == "shutdown"
                    else "queue_action_sleep_note" if action == "sleep" else "")
        if note_key:
            self._show_message(TEXT[note_key])
        if action == "quit":
            self.close()
        else:
            _perform_queue_action(action)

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
        # HLS/DASH segment counts, shown beside the percentage (feature: segment progress).
        # Absent counts (every non-stream download) leave the cell exactly as before.
        if live is not None:
            segments = presenters.segments_text(getattr(live, "segments_done", None),
                                                getattr(live, "segments_total", None))
            if segments:
                percent = f"{percent}  {segments}"
        return (
            presenters.name_label(view.path, view.name),
            presenters.format_size(view.size),
            percent,
            speed_text,
            presenters.connections_text(
                live.active_workers if live is not None else 0, view.conns),
            eta_text,
            self._state_text(view),
            view.host or TEXT["not_available"],
        )

    def _state_text(self, view: DownloadView) -> str:
        """State column / details text; a queued row with a future start says when."""
        if view.state == "queued":
            scheduled = presenters.queued_start_label(getattr(view, "not_before", 0.0))
            if scheduled:
                return scheduled
        return presenters.state_label(view.state)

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
        """Show the rows matching BOTH the category and the text filter.

        Order: with no sort column this is exactly the controller order (unchanged behaviour);
        with one, ``presenters.sort_key`` plus a stable ``(name, id)`` tiebreaker makes the
        ordering total, so it never flickers between the 1-second refresh ticks even when the
        controller reorders.  The current selection is captured before the moves and re-applied
        afterwards for rows still visible.
        """
        needle = self._filter_text.get()
        visible = [view for view in self._views.values()
                   if self._matches_category(view.state) and presenters.matches_filter(view, needle)]
        if self._sort_column:
            column = self._sort_column
            live = self._live
            visible.sort(
                key=lambda view: (presenters.sort_key(column, view, live.get(view.id)),
                                  presenters.name_label(view.path, view.name).lower(), view.id),
                reverse=self._sort_desc)
        visible_ids = {view.id for view in visible}
        selection = tuple(self.tree.selection())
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
        # Restore the selection (only rows that survived the filter/sort), so a sort or a typed
        # filter never silently drops the highlighted row or the details pane.
        if selection:
            kept = tuple(iid for iid in desired if iid in selection)
            self.tree.selection_set(kept)
        self._update_empty_state(visible)
        # A filtered-out row is still a live download: only a row that left the controller
        # snapshot entirely may drop its progress sample.
        for iid in list(self._live):
            if iid not in self._views:
                self._live.pop(iid, None)

    def _update_empty_state(self, visible: list[DownloadView]) -> None:
        """Show the no-match line only when an active filter leaves the table empty."""
        if not visible and self._filter_text.get().strip():
            self._empty_label.grid()
        else:
            self._empty_label.grid_remove()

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

    # -- click-to-sort + filter --------------------------------------------

    def _on_sort(self, column: str) -> None:
        """Heading click: same column toggles direction, a new column sorts ascending."""
        if self._closed:
            return
        if self._sort_column == column:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_column = column
            self._sort_desc = False
        self._render_headings()
        self._reconcile_rows()

    def _render_headings(self) -> None:
        """Re-render every heading so exactly one carries the sort arrow (base text preserved)."""
        for name, heading_key, _width, _stretch in COLUMNS:
            text = TEXT[heading_key]
            if self._sort_column == name:
                text += " ▲" if not self._sort_desc else " ▼"
            self.tree.heading(name, text=text, anchor="w")

    def _on_filter_change(self, _event: object = None) -> None:
        """Typing re-filters the in-memory snapshot only (never re-reads the controller)."""
        if self._closed:
            return
        self._reconcile_rows()

    def _on_filter_clear(self) -> None:
        """Clear button: empty the filter and reconcile back to the full category view."""
        if self._closed:
            return
        self._filter_text.set("")
        self._reconcile_rows()
        self.filter_entry.focus_set()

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
            self._sha_copy_button.state(["disabled"])
            self._progress_var.set(0.0)
            return
        self._detail_hint.configure(text="")
        live = self._live.get(view.id)
        downloaded = live.downloaded if live is not None else view.downloaded
        total = live.total if live is not None and live.total is not None else view.size
        speed = live.speed if live is not None else 0.0
        progress_text = presenters.size_pair(downloaded, total)
        if live is not None:
            segments = presenters.segments_text(getattr(live, "segments_done", None),
                                                getattr(live, "segments_total", None))
            if segments:
                progress_text = f"{progress_text}  {segments}"
        values = {
            "file": presenters.name_label(view.path, view.name),
            "folder": os.fspath(Path(view.path).parent),
            "size": presenters.format_size(view.size),
            "progress": progress_text,
            "speed": presenters.format_speed(speed),
            "eta": presenters.format_eta(presenters.eta_seconds(downloaded, total, speed)),
            "conns": str(view.conns),
            "state": self._state_text(view),
            "error": view.error or "",
            "sha256": (presenters.digest_text(getattr(view, "expected_sha256", None))
                       or TEXT["not_available"]),
        }
        for key, value in values.items():
            self._detail_vars[key].set(value)
        # The full digest of the FILE (not the expectation) is only computable once the
        # file exists complete on disk, so copying is offered exactly for finished rows,
        # and never while a computation is already in flight.
        can_copy = view.state == "complete" and not self._sha_copy_busy
        self._sha_copy_button.state(["!disabled"] if can_copy else ["disabled"])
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
        self._sha_copy_button.state(["disabled"])
        self._progress_var.set(0.0)

    # -- copy SHA-256 (off the Tk thread) ------------------------------------

    def _copy_sha256(self) -> None:
        """Hash the selected finished file off the Tk thread, then copy it on this thread.

        ``sha256_file`` reads the whole file: on a multi-gigabyte download a synchronous call
        here would freeze the window for seconds.  The worker thread only hashes and posts a
        tuple to ``self._sha_results`` (it never touches Tk); the clipboard write happens in
        :meth:`_poll_sha_result`, on the Tk thread.
        """
        if self._closed or self._sha_copy_busy:
            return
        download_id = self._selected_id()
        view = self._views.get(download_id) if download_id else None
        if view is None or view.state != "complete" or not view.path:
            return
        self._sha_copy_busy = True
        self._sha_copy_button.state(["disabled"])
        self._show_message(TEXT["status_sha_copying"])
        threading.Thread(target=_sha256_copy_worker, args=(view.path, self._sha_results),
                         name=SHA_COPY_THREAD, daemon=True).start()
        self._schedule_sha_poll()

    def _schedule_sha_poll(self) -> None:
        if not self._closed and self._sha_poll_id is None:
            self._sha_poll_id = self.root.after(100, self._poll_sha_result)

    def _poll_sha_result(self) -> None:
        self._sha_poll_id = None
        if self._closed:
            return
        try:
            kind, payload = self._sha_results.get_nowait()
        except queue.Empty:
            self._schedule_sha_poll()
            return
        self._sha_copy_busy = False
        if kind == "ok":
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(payload)
            except tk.TclError as exc:  # pragma: no cover - clipboard is owned by us here
                self._show_message(TEXT["status_sha_failed"].format(message=exc))
            else:
                self._show_message(TEXT["status_sha_copied"].format(
                    digest=presenters.digest_text(payload)))
        else:
            self._show_message(TEXT["status_sha_failed"].format(message=payload))
        # Let the row refresh re-arm (or keep down) the button from the view's state.
        self._update_details()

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
            self._drain_add_results()
            self._update_details()
            self._update_status()
            self._maybe_queue_action()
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
                           max_conns=self.settings.max_conns, initial_url=initial_url,
                           auto_organise=self.settings.auto_organise)
        self.root.wait_window(dialog.window)
        if self._closed:
            return
        if dialog.result is None:
            return
        self._apply_add_result(dialog.result)

    def _apply_add_result(self, result: dict[str, object]) -> None:
        """Dispatch one dialog result; a batch (``"urls"``) goes to add_many.

        Split out of :meth:`_on_add` so the routing and the summary message are testable
        without a modal dialog.  A single ``"url"`` result follows exactly the same call
        and error handling as before.
        """
        if "urls" in result:
            urls = [str(url) for url in result["urls"]]  # type: ignore[union-attr]
            batch = {key: value for key, value in result.items() if key != "urls"}
            try:
                reports = self.controller.add_many(urls, **batch)
            except (ValueError, RuntimeError) as exc:
                messagebox.showerror(TEXT["error_title"],
                                     TEXT["add_rejected"].format(message=exc),
                                     parent=self.root)
                return
            self._show_message(self._batch_summary(reports))
            self._sync_rows()
            self._drain_add_results()
            return
        try:
            self.controller.add(**result)
        except ValueError as exc:
            messagebox.showerror(TEXT["error_title"],
                                 TEXT["add_rejected"].format(message=exc), parent=self.root)

    @staticmethod
    def _batch_summary(reports: list[AddResult]) -> str:
        """One honest line per batch: what was queued and why anything was not."""
        added = sum(1 for report in reports if report.kind == "added")
        bad = [report for report in reports if report.kind == "bad"]
        truncated = [report for report in reports if report.kind == "truncated"]
        message = TEXT["add_batch_summary"].format(added=added,
                                                   skipped=len(bad) + len(truncated))
        if bad:
            message += TEXT["add_batch_skipped_reason"].format(
                reason=bad[0].reason or bad[0].url or bad[0].kind)
        if truncated:
            message += " " + TEXT["add_batch_too_many"].format(max=MAX_BATCH)
        return message

    def _drain_add_results(self) -> None:
        """Surface add-path notices: highlight duplicated rows and say so in the status bar."""
        if self._closed:
            return
        try:
            results = self.controller.take_add_results()
        except Exception:  # pragma: no cover - controller shutting down mid-tick
            return
        duplicates = [result for result in results
                      if result.kind == "duplicate" and result.download_id]
        if not duplicates:
            return
        for result in duplicates:
            self._highlight_download(result.download_id)
        last = duplicates[-1]
        view = self._views.get(last.download_id)
        name = view.name if view is not None else (last.url or last.download_id)
        self._show_message(TEXT["add_duplicate"].format(name=name))

    def _highlight_download(self, download_id: str | None) -> None:
        """Select and reveal a row if it exists (a filtered row stays silently untargeted)."""
        if not download_id or not self.tree.exists(download_id):
            return
        self.tree.selection_set(download_id)
        self.tree.see(download_id)

    # -- row context menu ----------------------------------------------------

    def _on_right_click(self, event: tk.Event) -> str | None:
        """Right-click on the table: the row under the pointer becomes the menu target."""
        if self._closed:
            return None
        iid = self.tree.identify_row(event.y)
        self._menu_row = iid or None
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self._configure_menu()
        if iid:
            self._row_menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _configure_menu(self) -> None:
        view = self._views.get(self._menu_row) if self._menu_row else None
        completed = sum(1 for v in self._views.values() if v.state == "complete")
        for action, item_index in self._menu_indices.items():
            enabled = _menu_state(action, view)
            if action == "clear_completed":
                # The count lives in the label: it reports the whole list, not the row.
                self._row_menu.entryconfigure(
                    item_index, label=TEXT["clear_completed_count"].format(count=completed),
                    state="normal" if enabled else "disabled")
            elif action == "remove":
                # Remove now acts on the whole selection, so a multi-row selection gets a
                # count in the label; a single target keeps the plain "Remove".
                count = len(self._selected_ids())
                label = (TEXT["action_remove_count"].format(count=count)
                         if count > 1 else TEXT["action_remove"])
                self._row_menu.entryconfigure(
                    item_index, label=label,
                    state="normal" if enabled else "disabled")
            else:
                self._row_menu.entryconfigure(item_index,
                                              state="normal" if enabled else "disabled")

    def _run_menu_action(self, action: str) -> None:
        download_id = self._menu_row
        if download_id is None:
            return
        view = self._views.get(download_id)
        if not _menu_state(action, view):
            return  # a disabled item never acts, even if its command fires
        try:
            if action == "start_now":
                self.controller.start_now(download_id)
            elif action == "move_up":
                self.controller.move(download_id, -1)
            elif action == "move_down":
                self.controller.move(download_id, 1)
            elif action == "retry":
                self.controller.retry(download_id)
            elif action == "show_error":
                self._show_row_error(download_id)
                return
            elif action == "open_file":
                self._open_file_for(view)
                return
            elif action == "remove":
                # ``_on_right_click`` deliberately keeps an existing multi-row selection when
                # the click lands inside it, so Remove must batch over the whole selection --
                # exactly like the toolbar button and the <Delete> key.  ``_selected_ids()`` is
                # the correct target set in both cases (it holds the single clicked row when
                # that row was outside any selection); fall back to the menu row only if the
                # selection is somehow empty.
                self._confirm_remove(self._selected_ids() or [download_id])
                return
            elif action == "clear_completed":
                self._clear_completed()
                return
        except Exception as exc:  # surfaced like the toolbar batch path, never raises to Tk
            self._show_message(TEXT["batch_rejected"].format(
                action=TEXT[f"action_{action}"], message=exc))
            return
        self._sync_rows()

    def _show_row_error(self, download_id: str) -> None:
        """Select the row, refresh the details pane, and echo the failure reason.

        The stored error was scrubbed on the controller thread, so whatever reaches here
        can already not carry a proxy password.
        """
        self._highlight_download(download_id)
        self._update_details()
        view = self._views.get(download_id)
        if view is None or not view.error:
            self._show_message(TEXT["error_no_message"])
            return
        self._show_message(view.error)

    def _on_pause(self) -> None:
        self._apply_to_selection("pause", ("active", "queued"), "toolbar_pause")

    def _on_resume(self) -> None:
        self._apply_to_selection("resume", ("paused", "failed", "canceled"),
                                 "toolbar_resume")

    def _on_remove(self) -> None:
        """Toolbar Remove (and the <Delete> key): always confirm through the dialog."""
        self._confirm_remove(self._selected_ids())

    def _on_delete_key(self, _event: object = None) -> str:
        self._on_remove()
        return "break"

    def _confirm_remove(self, download_ids: list[str]) -> None:
        """Ask once for the whole selection, then remove each row with that choice.

        ``wait_window`` runs on the Tk thread here, exactly like every other dialog in
        this window; the file-deletion decision travels to the controller as a flag and
        the controller alone derives the paths (from the record, never from the view).
        """
        targets = summarise_targets(self._views.get(download_id)
                                    for download_id in download_ids)
        if not targets:
            return
        dialog = RemoveDialog(self.root, targets)
        self.root.wait_window(dialog.window)
        if self._closed or dialog.result is None:
            return  # cancel: not one controller call happens
        delete_files = bool(dialog.result.get("delete_files"))
        for target in targets:
            try:
                self.controller.remove(target.download_id, delete_files)
            except Exception as exc:  # one rejection never aborts the rest
                self._show_message(TEXT["batch_rejected"].format(
                    action=TEXT["toolbar_remove"], message=exc))
        self._sync_rows()

    def _clear_completed(self) -> None:
        """Remove every completed download from the list, leaving its files on disk."""
        for download_id, view in list(self._views.items()):
            if view.state != "complete":
                continue
            try:
                self.controller.remove(download_id, False)
            except Exception as exc:
                self._show_message(TEXT["batch_rejected"].format(
                    action=TEXT["action_clear_completed"], message=exc))
        self._sync_rows()

    def _open_file_for(self, view: DownloadView) -> None:
        """Hand the finished file to the shell (same off-list idiom as the folder open)."""
        path = str(view.path or "")
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except OSError:
            messagebox.showerror(TEXT["error_title"],
                                 TEXT["open_file_failed"].format(path=path),
                                 parent=self.root)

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

    @property
    def tray_active(self) -> bool:
        """True when a persistent notify icon is live (and safe to hide the window behind)."""
        return self._tray_started and self._tray.alive

    def _poll_tray(self) -> None:
        """Translate queued tray events ("restore" / "quit") into Tk actions. Never raises."""
        self._tray_poll_id = None
        if self._closed:
            return
        try:
            for event in self._tray.drain_events():
                if event == "restore":
                    self._restore_from_tray()
                elif event == "quit":
                    self.close()
                    return
        except Exception:  # noqa: BLE001 - a dead tray must not break the UI tick
            pass
        if not self._closed:
            self._tray_poll_id = self.root.after(120, self._poll_tray)

    def _restore_from_tray(self) -> None:
        """Bring a window hidden by ``close_to_tray`` back to the foreground."""
        try:
            self.root.deiconify()
            if self.root.state() != "normal":
                self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:  # pragma: no cover - a torn-down root is not worth a crash
            pass

    def _on_close_request(self) -> None:
        """The window's X button.

        Closing the window of a download manager should not stop a 6 GB transfer, so by
        default the app keeps running and downloads continue.  When a persistent tray icon is
        live the window is hidden to the notification area; otherwise it minimises to the
        taskbar.  Quit (toolbar, or the tray's right-click menu) is the real exit.
        """
        if self.settings.close_to_tray:
            if self.tray_active:
                self._show_message(TEXT["status_minimised"])
                self.root.withdraw()
            else:
                self._show_message(TEXT["status_minimised_taskbar"])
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
        old_queue_action = getattr(self.settings, "on_queue_finish", "nothing")
        self.settings = dialog.result
        if self.settings.on_queue_finish != old_queue_action:
            # Re-arm so a freshly-chosen queue-finish action can take effect even if the
            # queue happened to be idle at the moment it was chosen.
            self._queue_action_done = False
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

    def _save_geometry(self) -> None:
        """Persist a usable window geometry on shutdown; never let a write block closing.

        A Tk root reports ``1x1+0+0`` from :meth:`~tkinter.Misc.winfo_geometry` while it is
        iconified or withdrawn (measured on this build), so the pre-existing code happily saved a
        degenerate ``1x1+0+0`` whenever shutdown ran from a minimised state - the normal case, since
        ``_on_close_request`` hides the window (withdraws to the tray, or iconifies to the taskbar)
        under ``close_to_tray`` and the auto-update restart calls ``close()`` from there.  Only a
        ``normal`` window whose size still meets the minimums is worth remembering.  The on-screen
        position test stays in :meth:`_apply_geometry` on the next launch, because this run's screen
        layout is exactly what we want to recall.  A ``replace`` copy is saved, never the live object.
        """
        try:
            if self.root.state() != "normal":
                # iconic / withdrawn / zoomed: winfo_geometry is not a size the user would want.
                return
            geometry = _normalize_geometry(self.root.winfo_geometry())
            if not geometry:
                return
            match = _GEOMETRY_APPLY.match(geometry)
            if match is None:
                return
            if int(match.group(1)) < MIN_WIDTH or int(match.group(2)) < MIN_HEIGHT:
                # Refuse a below-minimum (e.g. a ``1x1`` slipped past a normal-state read) value.
                return
            save_settings(replace(self.settings, window_geometry=geometry))
        except Exception:  # noqa: BLE001 - a settings write failure must never block shutdown
            pass

    def close(self) -> None:
        """Stop the pump, close the controller (bounded join) and destroy the window."""
        if self._closed:
            return
        self._save_geometry()  # remember size/position while the root is still alive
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
        # Remove the tray icon before the window goes away. stop() is idempotent and never
        # raises, and it joins the tray thread so no notify icon can outlive the process.
        attempt(self._tray.stop)
        # stop() can fail before Tcl removes its timer; retry through the root, while
        # EventPump's stopped guard makes any callback that survives inert.
        pump_callback_id = self.pump._after_id
        self.pump._after_id = None
        if pump_callback_id is not None:
            attempt(lambda: self.root.after_cancel(pump_callback_id))
        if self._api is not None:
            api, self._api = self._api, None
            attempt(api.stop)
        for attr in ("_refresh_id", "_update_poll_id", "_clipboard_after_id", "_sha_poll_id",
                     "_tray_poll_id"):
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
