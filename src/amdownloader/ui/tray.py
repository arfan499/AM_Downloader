"""A persistent Windows notification-area (system-tray) icon for AM Downloader.

Standard library only (``ctypes`` / ``ctypes.wintypes``); the module imports cleanly on any
platform so ``from .tray import TrayIcon`` never breaks a non-Windows run or a unit test.

The contract that keeps the Tk thread and the Win32 message loop safe:

* Every Win32 call happens on one daemon thread named ``"amdl-tray"``.  Only ``start``,
  ``stop``, ``show_balloon``, ``drain_events`` and ``alive`` are ever called from the Tk
  thread, and none of them touch a widget, ``MainWindow`` or Tk.
* The tray thread talks outward through ``queue.SimpleQueue`` only: mouse/menu events go to
  :meth:`drain_events`, and balloon requests come back in through a private ``WM_APP``
  message that the loop handles.
* ``start`` returns ``False`` (never raises) on a non-Windows platform, on any exception, or
  when the notify icon cannot be added, so the caller can fall back to the taskbar.
* ``stop`` is idempotent, safe after a failed ``start``, and guarantees the icon is removed
  (``Shell_NotifyIconW(NIM_DELETE)``) before the thread exits, so no test can leave a real
  icon in the notification area.
"""

from __future__ import annotations

import ctypes
import os
import queue
import sys
import threading
from ctypes import wintypes

# -- Shell_NotifyIcon / NOTIFYICONDATA ------------------------------------------------------
NIM_ADD = 0x0
NIM_MODIFY = 0x1
NIM_DELETE = 0x2
NIF_MESSAGE = 0x1
NIF_ICON = 0x2
NIF_TIP = 0x4
NIF_INFO = 0x10
NIIF_INFO = 0x1

# -- Window messages ------------------------------------------------------------------------
WM_USER = 0x0400
WM_APP = 0x8000
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_TIMER = 0x0113
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B

# -- Menu tracking flags --------------------------------------------------------------------
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800

# -- LoadImage flags / constants ------------------------------------------------------------
LR_LOADFROMFILE = 0x0010
IMAGE_ICON = 1

# -- Shared icon / message-only window ------------------------------------------------------
IDI_APPLICATION = 32512
HWND_MESSAGE = -3

# The callback id we register with the shell, and the menu command ids it returns.
_CALLBACK_MSG = WM_USER + 1
_MENU_SHOW = 1
_MENU_QUIT = 2
_BALLOON_MS = 8000
_CLASS_NAME = "AMDLTrayWnd"

# ctypes signature for a window procedure (LRESULT, HWND, UINT, WPARAM, LPARAM).
_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint32,
                              ctypes.c_size_t, ctypes.c_size_t)


class _NotifyIconDataW(ctypes.Structure):
    """``NOTIFYICONDATAW``.  The trailing members match the Shell5+ layout Windows 10/11 uses."""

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
    """``WNDCLASSEXW``."""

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


def _on_windows() -> bool:
    """Platform predicate the whole tray gates on.  Exposed so tests can patch it."""
    return os.name == "nt"


def command_for_event(event_word: int) -> str | None:
    """Map a raw mouse ``event_word`` from the tray callback to a semantic command.

    Pure and Win32-free so it is unit-testable anywhere.  Left button (single or double)
    restores the window; the right button and a keyboard/menu key open the popup; anything
    else is ignored.
    """
    if event_word in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
        return "restore"
    if event_word in (WM_RBUTTONUP, WM_CONTEXTMENU):
        return "menu"
    return None


class TrayIcon:
    """One persistent notify-icon owned by a single daemon message-loop thread.

    The Tk thread only calls the public methods; it never touches a Win32 handle.
    """

    def __init__(self, tip: str = "AM Downloader", icon_path=None,
                 menu_show: str = "Show AM Downloader", menu_quit: str = "Quit") -> None:
        self._tip = tip
        self._icon_path = icon_path
        self._menu_show = menu_show
        self._menu_quit = menu_quit
        self._thread: threading.Thread | None = None
        self._hwnd: int | None = None          # raw HWND kept as an int (c_void_p value)
        self._events: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._balloons: queue.SimpleQueue[tuple[str, str, int]] = queue.SimpleQueue()
        self._alive = False
        # Set on the tray thread once handles exist; used by the helper callbacks.
        self._user32 = None
        self._shell32 = None
        self._nid = None

    # -- public API (Tk thread) ------------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self._alive

    def start(self) -> bool:
        """Spawn the tray thread and wait for it to report whether the icon was added.

        Returns False (never raises) off Windows, if already started, or on any failure.
        """
        if not _on_windows() or self._thread is not None:
            return False
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,),
                                        name="amdl-tray", daemon=True)
        try:
            self._thread.start()
        except Exception:  # noqa: BLE001 - thread-spawn failure is a soft failure
            self._thread = None
            return False
        ready.wait(5.0)
        return self._alive

    def stop(self) -> None:
        """Ask the thread to close and join it.  Idempotent, never raises."""
        thread = self._thread
        if thread is None:
            self._alive = False
            return
        try:
            hwnd = self._hwnd
            if hwnd and self._user32 is not None:
                self._user32.PostMessageW(ctypes.c_void_p(hwnd), WM_CLOSE, 0, 0)
        except Exception:  # noqa: BLE001
            pass
        thread.join(2.0)
        self._alive = False

    def show_balloon(self, title: str, text: str, timeout_ms: int = _BALLOON_MS) -> bool:
        """Queue an info balloon on the persistent icon.  Returns False when not alive."""
        if not self._alive or not self._hwnd or self._user32 is None:
            return False
        try:
            self._balloons.put((title or "", text or "", max(0, int(timeout_ms))))
            self._user32.PostMessageW(ctypes.c_void_p(self._hwnd), WM_APP, 0, 0)
            return True
        except Exception:  # noqa: BLE001 - a lost balloon is not worth a crash
            return False

    def drain_events(self) -> list[str]:
        """Pop every queued ``"restore"`` / ``"quit"`` command, in order, and empty the queue."""
        out: list[str] = []
        while True:
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                break
        return out

    # -- tray thread (Win32) ---------------------------------------------------------------

    def _configure(self, user32, shell32) -> None:
        """Declare restypes/argtypes once so pointers are not truncated on x64."""
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                               ctypes.c_size_t, ctypes.c_size_t]
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.CreateWindowExW.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                           ctypes.c_uint32, ctypes.c_int32, ctypes.c_int32,
                                           ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p,
                                           ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        user32.PostQuitMessage.argtypes = [ctypes.c_int32]
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WndClassExW)]
        user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
        user32.DestroyWindow.argtypes = [ctypes.c_void_p]
        user32.DestroyIcon.argtypes = [ctypes.c_void_p]
        user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                        ctypes.c_size_t, ctypes.c_size_t]
        user32.GetMessageW.restype = ctypes.c_int
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p,
                                       ctypes.c_uint, ctypes.c_uint]
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.CreatePopupMenu.restype = ctypes.c_void_p
        user32.AppendMenuW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                                       ctypes.c_wchar_p]
        user32.DestroyMenu.argtypes = [ctypes.c_void_p]
        user32.TrackPopupMenu.restype = ctypes.c_int
        user32.TrackPopupMenu.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
                                          ctypes.c_int, ctypes.c_uint, ctypes.c_void_p,
                                          ctypes.c_void_p]
        user32.RegisterWindowMessageW.restype = ctypes.c_uint
        user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
        user32.LoadIconW.restype = ctypes.c_void_p
        user32.LoadImageW.restype = ctypes.c_void_p
        shell32.Shell_NotifyIconW.restype = ctypes.c_int32
        shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint32, ctypes.POINTER(_NotifyIconDataW)]
        shell32.ExtractIconExW.restype = ctypes.c_uint
        shell32.ExtractIconExW.argtypes = [ctypes.c_wchar_p, ctypes.c_int,
                                           ctypes.POINTER(ctypes.c_void_p),
                                           ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]

    def _resolve_icon(self, user32, shell32, instance):
        """Return ``(hicon, created)`` following the packet's resolution order.

        Never raises; a null handle still lets the thread run (the shell shows a default
        glyph but the tooltip and menu keep working).
        """
        # 1. an explicit .ico file from disk
        if self._icon_path and os.path.isfile(self._icon_path):
            try:
                h = user32.LoadImageW(instance, str(self._icon_path), IMAGE_ICON,
                                      16, 16, LR_LOADFROMFILE)
                if h:
                    return h, True
            except Exception:  # noqa: BLE001
                pass
        # 2. the embedded icon of the frozen executable
        if getattr(sys, "frozen", False):
            try:
                large = ctypes.c_void_p()
                small = ctypes.c_void_p()
                n = shell32.ExtractIconExW(sys.executable, 0,
                                           ctypes.byref(large), ctypes.byref(small), 1)
                if n and small.value:
                    return small.value, True
                if n and large.value:
                    return large.value, True
            except Exception:  # noqa: BLE001
                pass
        # 3. the stock application icon (shared handle: must NOT be destroyed)
        try:
            h = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
            return h, False
        except Exception:  # noqa: BLE001
            return None, False

    def _run(self, ready: threading.Event) -> None:
        user32 = None
        shell32 = None
        nid = None
        icon_created = False
        hicon = None
        instance = 0
        callback = None
        taskbar_created = 0
        try:
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            self._user32 = user32
            self._shell32 = shell32
            self._configure(user32, shell32)
            instance = ctypes.windll.kernel32.GetModuleHandleW(None)

            def wnd_proc(hw, msg, wparam, lparam):
                if msg == _CALLBACK_MSG:
                    command = command_for_event(int(lparam) & 0xFFFF)
                    if command == "restore":
                        self._events.put("restore")
                    elif command == "menu":
                        self._track_menu(hw)
                    return 0
                if msg == WM_APP:
                    self._flush_balloons()
                    return 0
                if taskbar_created and msg == taskbar_created:
                    self._readd()
                    return 0
                if msg == WM_CLOSE:
                    user32.DestroyWindow(hw)
                    return 0
                if msg == WM_DESTROY:
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hw, msg, wparam, lparam)

            callback = _WNDPROC(wnd_proc)  # must stay referenced for the whole loop
            taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

            cls = _WndClassExW()
            cls.cbSize = ctypes.sizeof(cls)
            cls.lpfnWndProc = ctypes.cast(callback, ctypes.c_void_p)
            cls.hInstance = instance
            cls.lpszClassName = _CLASS_NAME
            if not user32.RegisterClassExW(ctypes.byref(cls)):
                return
            try:
                hwnd = user32.CreateWindowExW(
                    0, _CLASS_NAME, "AMDLTray", 0, 0, 0, 0, 0,
                    ctypes.c_void_p(HWND_MESSAGE), None, instance, None)
                if not hwnd:
                    return
                self._hwnd = int(hwnd)
                hicon, icon_created = self._resolve_icon(user32, shell32, instance)
                nid = _NotifyIconDataW()
                nid.cbSize = ctypes.sizeof(nid)
                nid.hWnd = hwnd
                nid.uID = 1
                nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
                nid.uCallbackMessage = _CALLBACK_MSG
                nid.hIcon = hicon
                nid.szTip = self._tip
                self._nid = nid
                added = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
                if not added:
                    self._nid = None
                    self._hwnd = None
                    user32.DestroyWindow(hwnd)
                    return
                self._alive = True
            finally:
                ready.set()

            # Blocking message loop; stop() wakes it with PostMessageW(WM_CLOSE), whose
            # handler destroys the window, whose WM_DESTROY posts the quit that ends the loop.
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except Exception:  # noqa: BLE001 - a broken tray never crashes the app
            self._alive = False
            if not ready.is_set():
                ready.set()
        finally:
            # Tear everything down on every exit path, so no real icon survives the thread.
            try:
                if nid is not None:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            except Exception:  # noqa: BLE001
                pass
            try:
                if hicon and icon_created and user32 is not None:
                    user32.DestroyIcon(ctypes.c_void_p(hicon))
            except Exception:  # noqa: BLE001
                pass
            try:
                if instance and user32 is not None:
                    user32.UnregisterClassW(_CLASS_NAME, instance)
            except Exception:  # noqa: BLE001
                pass
            self._nid = None
            self._alive = False
            self._hwnd = None

    def _readd(self) -> None:
        """Re-issue NIM_ADD after explorer restarts the taskbar (TaskbarCreated broadcast)."""
        try:
            if self._nid is not None and self._shell32 is not None:
                self._nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
                self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._nid))
        except Exception:  # noqa: BLE001
            pass

    def _flush_balloons(self) -> None:
        """Drain queued balloon requests and apply them via NIM_MODIFY / NIF_INFO."""
        try:
            if self._nid is None or self._shell32 is None:
                return
            while True:
                try:
                    title, text, timeout = self._balloons.get_nowait()
                except queue.Empty:
                    break
                self._nid.uFlags = NIF_INFO
                self._nid.dwInfoFlags = NIIF_INFO
                self._nid.uTimeout = max(0, int(timeout))
                self._nid.szInfoTitle = (title or "")[:63]
                self._nid.szInfo = (text or "")[:255]
                self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
        except Exception:  # noqa: BLE001
            pass

    def _track_menu(self, hwnd) -> None:
        """Show the Show/Quit popup right here on the tray thread; push the chosen command."""
        menu = None
        try:
            user32 = self._user32
            menu = user32.CreatePopupMenu()
            user32.AppendMenuW(menu, MF_STRING, _MENU_SHOW, self._menu_show)
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, _MENU_QUIT, self._menu_quit)
            user32.SetForegroundWindow(hwnd)
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            result = user32.TrackPopupMenu(
                menu, TPM_RIGHTBUTTON | TPM_RETURNCMD,
                int(pt.x), int(pt.y), 0, hwnd, None)
            # Standard dismissal trick: without it a click outside can leave the menu grabbing.
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
            if result == _MENU_SHOW:
                self._events.put("restore")
            elif result == _MENU_QUIT:
                self._events.put("quit")
        except Exception:  # noqa: BLE001
            pass
        finally:
            if menu:
                try:
                    self._user32.DestroyMenu(menu)
                except Exception:  # noqa: BLE001
                    pass
