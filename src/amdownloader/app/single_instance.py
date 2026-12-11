"""Single-instance guard: stop a second invisible process and surface the running window.

Two failures made the shipped window unreachable for the owner:

* There was no single-instance guard at all. Launching AM Downloader from the Start Menu or the
  Desktop shortcut while it was already running (or the login entry fired a second time) simply
  started another ``tkinter`` process. Its window could land anywhere - most painfully minimised
  or off-screen - and nothing brought the *first* instance's window forward: the only route back to
  a minimised window was clicking its taskbar button (measured to exist), and a second, invisible
  process never offered even that. So "it is open but you cannot see it, and opening it again does
  not help" was entirely possible.

* ``run_gui`` iconified the root before the window had ever been mapped, and ``_save_geometry``
  could persist a degenerate ``1x1+0+0`` read from a minimised window.

This module gives ``run_gui`` a way to say "an instance is already running; show its window
instead of starting another". Stdlib only (ctypes); Windows-first; it must never raise and never
block the app: on a platform where the guard cannot work, :func:`acquire` returns ``True`` (no
guard) and :func:`activate_existing` returns ``False`` (nothing found).
"""

from __future__ import annotations

# Windows error raised by CreateMutexW when the named object already exists (whether or not this
# process created it - verified on this machine: a same-process second CreateMutexW also returns
# 183, which is why :func:`acquire` tracks the names this process holds, see _HELD_NAMES).
_ERROR_ALREADY_EXISTS = 183

#: ``SW_RESTORE`` - un-minimise (or un-maximise) and activate a window.
_SW_RESTORE = 9

#: ``FlashWindowEx`` flags: FLASHW_ALL (blink both caption and taskbar button) combined with
#: FLASHW_TIMERNOFG (keep flashing until the window reaches the foreground). Used as the visible
#: signal when Windows refuses our focus change (e.g. the lock screen holds the foreground).
_FLASHW_ALL = 0x00000003
_FLASHW_TIMERNOFG = 0x0000000C

#: The Win32 class Tk gives a top-level ``tk.Tk()`` window. It is the reliable marker that a
#: candidate is one of *our* windows rather than some other app that happens to share the title.
_TK_TOPLEVEL_CLASS = "TkTopLevel"

#: Handles for mutexes this process successfully created. A mutex handle must stay open for the
#: whole process lifetime or the guard would release the moment the local variable is collected.
_MUTEX_HANDLES: list = []

#: Mutex names this process already holds, so a second :func:`acquire` for the same name is treated
#: as "still us", not as a competing instance.
_HELD_NAMES: set[str] = set()


def _matches(cls: str, title: str, wanted: str) -> bool:
    """Pure window-selection rule: True when *cls* is a Tk top-level titled exactly *wanted*.

    Kept free of any Windows call so a unit test can pin the matching rule without a real window.
    The title is matched exactly (not as a prefix) because the app title is fixed by
    ``ui.strings.TEXT["app_title"]``; a different, e.g. dialog, title must not be grabbed.
    """
    return cls == _TK_TOPLEVEL_CLASS and title == wanted


def _prefers(cls: str, title: str, wanted: str, iconic: bool) -> bool:
    """Pure: True when a matching candidate is one to surface ahead of a minimised one.

    It must be a match (see :func:`_matches`) *and* currently non-iconic: a window already shown
    on screen is a better activation target than one that is minimised.
    """
    return _matches(cls, title, wanted) and not iconic


def _select_candidate(candidates, wanted: str):
    """Index into *candidates* of the window to activate, or ``None`` when nothing matches.

    Pure so a unit test can pin it without real windows. ``candidates`` is the Z-ordered list of
    ``(class, title, iconic)`` tuples as reported by the window manager. The rule (correction for
    the v0.6.2 dialog title-collision): prefer the first candidate that is a matching *visible*
    (non-iconic) window; if every match is iconic, fall back to the first match so a single
    minimised window is still restored. The update-restart prompt is a ``TkTopLevel`` carrying
    ``TEXT["app_title"]``, so it collides with the main window; Z-order alone can otherwise surface
    the dialog instead of the window the user needs.

    Note: when two *non-iconic* matches exist at once, the first in Z-order still wins; the iconic
    rank alone cannot separate a visible dialog from a visible main window.
    """
    fallback = None
    for index, (cls, title, iconic) in enumerate(candidates):
        if _prefers(cls, title, wanted, iconic):
            return index  # a visible matching window: the best possible target, stop here
        if fallback is None and _matches(cls, title, wanted):
            fallback = index  # remember the first (iconic) match as the last-resort answer
    return fallback


def acquire(name: str = "AMDownloader.SingleInstance") -> bool:
    """Take the named mutex for this process; False only when *another* process holds it.

    Returns True (guard disabled) whenever the platform cannot provide a mutex or the call fails,
    so an environment we did not anticipate never prevents the app from starting.
    """
    if name in _HELD_NAMES:
        # We created this mutex earlier in the same process: it is still ours, not another copy.
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(None, False, "Local\\" + name)
        if not handle:
            # Could not create it at all: do not treat that as "another instance running".
            return True
        if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
            # A *different* process holds it (this one never took the name, per _HELD_NAMES above).
            # Close the handle we were just handed and report the collision.
            try:
                kernel32.CloseHandle(handle)
            except Exception:  # pragma: no cover - CloseHandle failing is not actionable
                pass
            return False
        _MUTEX_HANDLES.append(handle)
        _HELD_NAMES.add(name)
        return True
    except Exception:
        # No kernel32 (not Windows) or any unexpected failure: fail open, let the app run.
        return True


def _window_text(user32, hwnd, size: int = 512) -> str:
    """Title-bar text of *hwnd*, or "" on any failure."""
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(size)
        length = user32.GetWindowTextW(hwnd, buffer, size)
        return buffer.value if length > 0 else ""
    except Exception:
        return ""


def _class_name(user32, hwnd, size: int = 256) -> str:
    """Win32 class name of *hwnd*, or "" on any failure."""
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(size)
        length = user32.GetClassNameW(hwnd, buffer, size)
        return buffer.value if length > 0 else ""
    except Exception:
        return ""


def _is_iconic(user32, hwnd) -> bool:
    """True when *hwnd* is minimised. Unknown/failure reports False (treated as a visible match)."""
    try:
        return bool(user32.IsIconic(hwnd))
    except Exception:
        return False


def activate_existing(title: str = "AM Downloader") -> bool:
    """Bring a running instance's main window back on screen AND to the front; True when one was
    found and restored.

    Walks *every* top-level window with EnumWindows, collects the Tk top-levels titled exactly
    *title*, and activates the best one via :func:`_select_candidate`: a matching window that is
    already visible is preferred over a minimised one, but a minimised match is still restored when
    nothing is visible (so a single window sent to the tray comes back). The modal update-restart
    prompt shares the class and title, which is why the full sweep + rank is used instead of the old
    stop-at-first-match.

    Restoration alone is not enough: if the window stays behind a fullscreen/other app it still
    reads as "open but I can't see it". Windows restricts ``SetForegroundWindow`` (a background
    process is often denied), so the focus attempt escalates (see :func:`_raise_to_front`) and, if
    every method still cannot win the foreground, the taskbar button flashes until the user looks at
    it. The return value reflects "a matching window was found and restored", **not** whether the OS
    permitted the focus change: it is ``True`` whenever a window was restored, ``False`` when nothing
    matched or the platform/Win32 calls are unavailable. Never raises.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        # Foreground/raise APIs. Every HWND argument and return MUST be typed as wintypes.HWND
        # (c_void_p): ctypes defaults to c_int, which would truncate a 64-bit window handle and make
        # the calls silently fail or compare wrong on a real 64-bit session.
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        user32.SwitchToThisWindow.restype = None
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL
        # FlashWindowEx takes a PFLASHWINFO pointer built at call time; leave its argtypes unset so a
        # ctypes byref() is accepted, and only pin the return type.
        user32.FlashWindowEx.restype = wintypes.BOOL
    except Exception:
        return False

    # (class, title, iconic, hwnd) for every top-level that matches the title, in EnumWindows order.
    candidates: list = []

    # A WINFUNCTYPE keeps its own reference to the Python callback while it is alive, and we hold
    # `proc` for the whole EnumWindows call, so the callback cannot be collected mid-enumeration.
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _visit(hwnd, _lparam) -> bool:  # noqa: ANN001 - Win32 passes HWND/LPARAM
        try:
            cls = _class_name(user32, hwnd)
            text = _window_text(user32, hwnd)
        except Exception:
            return True  # one unreadable window must not abort the sweep
        if _matches(cls, text, title):
            candidates.append((cls, text, _is_iconic(user32, hwnd), hwnd))
        return True  # keep enumerating so a visible match can outrank a minimised one

    proc = callback_type(_visit)
    try:
        user32.EnumWindows(proc, 0)
    except Exception:
        return False

    if not candidates:
        return False
    chosen = _select_candidate([(cls, text, iconic) for cls, text, iconic, _ in candidates], title)
    if chosen is None:  # pragma: no cover - candidates are pre-filtered to matches, so never None
        return False
    hwnd = candidates[chosen][3]

    # Un-minimise first (this is the part the return contract guarantees). If even this raises we
    # could not restore, so report failure rather than a False success.
    try:
        user32.ShowWindow(hwnd, _SW_RESTORE)
    except Exception:
        return False

    # Then do everything Windows still permits to raise it, flashing the taskbar if refused.
    try:
        _raise_to_front(user32, hwnd)
    except Exception:  # pragma: no cover - _raise_to_front is itself fail-safe
        pass
    return True


def _raise_to_front(user32, hwnd) -> bool:
    """Escalate the attempt to make *hwnd* the foreground window; True only if it actually worked.

    Windows blocks ``SetForegroundWindow`` for background processes, so try, in order:
    (a) a plain call; (b) the ``AttachThreadInput`` trick (merge our input queue with the current
    foreground window's thread, which re-enables the call for this turn); (c) ``SwitchToThisWindow``,
    the API the shell itself uses for Alt-Tab, which is permitted from more contexts. If none won,
    (d) flash the taskbar button (``FlashWindowEx`` with FLASHW_ALL | FLASHW_TIMERNOFG) so there is
    still a visible signal even though we cannot take the focus (e.g. the lock screen holds it).
    Every step is individually guarded: this never raises and always returns a bool.
    """
    from ctypes import wintypes

    def _foreground() -> bool:
        try:
            return user32.GetForegroundWindow() == hwnd
        except Exception:
            return False

    # (a) plain attempt.
    try:
        if user32.SetForegroundWindow(hwnd) and _foreground():
            return True
    except Exception:
        pass

    # (b) AttachThreadInput to the foreground thread, then retry. Merging our thread's input queue
    # with the current foreground window's thread lets SetForegroundWindow succeed for this turn.
    attached = False
    our_thread = fg_thread = 0
    kernel32 = None
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    except Exception:
        kernel32 = None
    if kernel32 is not None:
        try:
            fg = user32.GetForegroundWindow()
            our_thread = kernel32.GetCurrentThreadId()
            fg_thread = user32.GetWindowThreadProcessId(fg, None)
            if fg_thread:
                attached = bool(user32.AttachThreadInput(our_thread, fg_thread, True))
        except Exception:
            attached = False
        if attached:
            try:
                user32.SetForegroundWindow(hwnd)
                user32.BringWindowToTop(hwnd)
            except Exception:
                pass
            finally:
                try:
                    user32.AttachThreadInput(our_thread, fg_thread, False)
                except Exception:
                    pass
            if _foreground():
                return True

    # (c) SwitchToThisWindow: the Alt-Tab path, allowed from more contexts than SetForegroundWindow.
    try:
        user32.SwitchToThisWindow(hwnd, True)
        if _foreground():
            return True
    except Exception:
        pass

    # (d) The OS still holds the foreground (lock screen / another app): give a visible signal.
    try:
        import ctypes

        class _FLASHWINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        info = _FLASHWINFO()
        info.cbSize = ctypes.sizeof(_FLASHWINFO)
        info.hwnd = hwnd
        info.dwFlags = _FLASHW_ALL | _FLASHW_TIMERNOFG
        info.uCount = 0
        info.dwTimeout = 0
        user32.FlashWindowEx(ctypes.byref(info), info.cbSize)
    except Exception:
        pass
    return False
