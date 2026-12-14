"""Start-with-Windows, via the per-user Run key (no admin rights, no Task Scheduler).

The value stores the exact command that launched the app, so a portable copy registers
itself and a moved copy simply re-registers.
"""

from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "AMDownloader"


def launch_command() -> str:
    """Return the command Windows should run at login for *this* installation.

    ``--minimized`` starts the app hidden in the notification area (falling back to a
    taskbar minimise when no tray icon could be created); the app still runs and is reopened
    by clicking the tray icon.
    """
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return f'"{executable}" --minimized'
    # Running from a source checkout: keep the interpreter and the module together.
    return f'"{executable}" -m amdownloader --minimized'


def is_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, VALUE_NAME)
        return bool(value)
    except Exception:  # pragma: no cover - not Windows, or never registered
        return False


def enable() -> bool:
    """Register the app to start at login. Returns False when the registry refuses."""
    try:
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, launch_command())
        return True
    except Exception:  # pragma: no cover - policy-blocked registry
        return False


def disable() -> bool:
    """Remove the login entry. Succeeds when nothing was registered."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False
    except Exception:  # pragma: no cover - not Windows
        return False


def set_enabled(enabled: bool) -> bool:
    return enable() if enabled else disable()


__all__ = ["VALUE_NAME", "disable", "enable", "is_enabled", "launch_command", "set_enabled"]
