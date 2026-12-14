"""``python -m amdownloader`` entry point: the GUI, with the CLI kept for scripts.

Dispatch rule: if any non-option argument is present (the CLI's URL positional), the
command-line engine runs exactly as before, so scripts and the integration tests that call
``python -m amdownloader URL -o out`` keep working.  Otherwise the window starts.

DPI awareness must be set before the Tk root exists, so tkinter is imported inside
:func:`run_gui`, after :func:`enable_dpi_awareness`.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

GUI_USAGE = (
    "AM Downloader\n"
    "\n"
    "  python -m amdownloader                 open the download manager\n"
    "  python -m amdownloader --minimized     start hidden in the notification area (used at login)\n"
    "  python -m amdownloader --smoke         create the window, pump once, exit 0\n"
    "  python -m amdownloader URL -o PATH     run the command-line engine\n"
)


def enable_dpi_awareness() -> bool:
    """Ask Windows for per-monitor DPI awareness; harmless when unavailable."""
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
        return True
    except Exception:
        return False


def looks_like_cli(argv: Sequence[str]) -> bool:
    """True when a positional argument (the CLI's URL) is present."""
    return any(not argument.startswith("-") for argument in argv)


def _write(text: str) -> None:
    """Write to stdout when one exists.

    A PyInstaller ``--windowed`` build has ``sys.stdout is None``, so an unguarded
    ``sys.stdout.write`` raises AttributeError and kills the process at startup.
    """
    stream = sys.stdout
    if stream is not None:
        stream.write(text)
        stream.flush()


def _ensure_streams() -> None:
    """Give a ``--windowed`` build somewhere to write.

    PyInstaller's windowed mode sets ``sys.stdout`` and ``sys.stderr`` to ``None``.
    Anything that prints — the CLI progress line, a traceback dump — would raise
    AttributeError and exit 1 before doing useful work. Point them at the null device.
    """
    import os

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    _ensure_streams()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if looks_like_cli(arguments):
        from amdownloader.cli import main as cli_main

        return cli_main(arguments)
    if "-h" in arguments or "--help" in arguments:
        _write(GUI_USAGE)
        return 0
    if "--version" in arguments or "-V" in arguments:
        from amdownloader import __version__

        _write(f"AM Downloader {__version__}\n")
        return 0
    return run_gui(smoke="--smoke" in arguments, minimized="--minimized" in arguments)


def run_gui(smoke: bool = False, minimized: bool = False) -> int:
    """Build the controller and window, then run (or smoke-test) the main loop."""
    import os
    import time

    enable_dpi_awareness()

    # Single-instance guard: launching a second copy (Start Menu / desktop shortcut / a repeat
    # login entry) used to start another process whose window could be invisible, leaving the user
    # with "it's running but I can't see it". When another instance already holds the mutex, bring
    # its window forward instead of starting a second one. --smoke (the release gate) and
    # AMDL_ALLOW_MULTI=1 (the test suite's independent windows) always start normally.
    if not smoke and os.environ.get("AMDL_ALLOW_MULTI") != "1":
        from amdownloader.app import single_instance

        if not single_instance.acquire():
            # Another instance holds the mutex: bring its window forward instead of starting a
            # second one. Retry a bounded number of times (the other process may still be
            # constructing its window - login entry plus a Start Menu click a second apart, or a
            # slow machine); stop as soon as a window is surfaced.
            surfaced = False
            for _attempt in range(10):
                if single_instance.activate_existing():
                    surfaced = True
                    break
                time.sleep(0.3)
            if surfaced:
                return 0
            # Failed to surface anything after the full window: FAIL OPEN and fall through to a
            # normal, visible start. Returning here would reproduce the owner's exact complaint -
            # a launch that exits silently and leaves nothing on screen.

    import tkinter as tk

    from amdownloader.app.controller import DownloadController
    from amdownloader.app.events import EventBus
    from amdownloader.app.settings import load_settings
    from amdownloader.ui.main_window import MainWindow

    settings = load_settings()
    bus = EventBus()
    controller = DownloadController(bus=bus, settings=settings)
    controller.start()

    root = tk.Tk()
    try:
        window = MainWindow(root, controller, settings)
        if smoke:
            window.pump.pump_once()
            _write("AM Downloader GUI ready\n")
            window.close()
            return 0
        if minimized:
            if window.tray_active:
                # Started at login with a persistent tray: hide the window entirely. The icon in
                # the notification area is the route back (left-click to reopen, right-click to
                # Quit) - exactly what a login launch should do, and nothing sits in the taskbar.
                root.withdraw()
            else:
                # No tray (non-Windows, or NIM_ADD refused): keep out of the way but stay reachable
                # from the taskbar. The old code called root.iconify() on a window that had never
                # been mapped (harness on this machine: ismapped=0/viewable=0, geometry reads
                # 1x1+0+0 at that point). Map it first so a normal window geometry is established
                # and a real taskbar button exists before minimising.
                root.update_idletasks()
                root.update()
                root.iconify()
        root.mainloop()
    finally:
        controller.close(timeout=5.0)
        bus.close()
        try:
            root.destroy()
        except tk.TclError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
