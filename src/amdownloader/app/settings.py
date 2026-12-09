"""User settings persisted as JSON in ``%LOCALAPPDATA%\\AMDownloader\\config.json``.

The file is optional: a missing or unreadable file yields sensible defaults instead of an
error, so a corrupt config can never stop the application from starting.  Values are
clamped on load, which also covers hand-edited files.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from amdownloader.util.paths import appdata_dir, default_download_dir

CONFIG_NAME = "config.json"
THEMES = ("light", "dark", "auto")
MIN_CONNS = 1
MAX_CONNS = 999
MIN_CONCURRENT = 1
MAX_CONCURRENT = 16


@dataclass(slots=True)
class Settings:
    """Everything the GUI remembers between runs."""

    default_folder: str
    max_conns: int = 64
    max_concurrent: int = 3
    clipboard_monitor: bool = False
    theme: str = "light"
    #: Let the engine choose the connection count from measured throughput, up to max_conns.
    auto_conns: bool = True
    #: Start with Windows (per-user Run key).
    start_with_windows: bool = False
    #: Close button minimises to the taskbar and keeps downloads running.
    close_to_tray: bool = True
    #: Local API for the browser extension.
    browser_api: bool = True
    api_port: int = 47823
    api_token: str = ""

    def normalized(self) -> "Settings":
        """Return a copy with every field inside its legal range."""
        theme = self.theme if self.theme in THEMES else "light"
        folder = self.default_folder or os.fspath(default_download_dir())
        return Settings(
            default_folder=folder,
            max_conns=_clamp(self.max_conns, MIN_CONNS, MAX_CONNS, 64),
            max_concurrent=_clamp(self.max_concurrent, MIN_CONCURRENT, MAX_CONCURRENT, 3),
            clipboard_monitor=bool(self.clipboard_monitor),
            theme=theme,
            auto_conns=bool(self.auto_conns),
            start_with_windows=bool(self.start_with_windows),
            close_to_tray=bool(self.close_to_tray),
            browser_api=True if self.browser_api is None else bool(self.browser_api),
            api_port=_clamp(self.api_port, 1024, 65535, 47823),
            api_token=str(self.api_token or ""),
        )


def _clamp(value: object, low: int, high: int, fallback: int) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))


def default_settings() -> Settings:
    return Settings(default_folder=os.fspath(default_download_dir())).normalized()

def config_path() -> Path:
    """Return the config file location (the directory is created on demand)."""
    return appdata_dir() / CONFIG_NAME


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """Read settings from *path* (or the default location); never raises."""
    target = Path(path) if path is not None else config_path()
    try:
        # utf-8-sig tolerates a BOM: Notepad and PowerShell both write one, and a BOM made
        # json.loads fail, which silently reset every setting to its default.
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default_settings()
    if not isinstance(raw, dict):
        return default_settings()
    known = {field.name for field in fields(Settings)}
    data = {key: value for key, value in raw.items() if key in known}
    if "default_folder" not in data or not isinstance(data["default_folder"], str):
        data["default_folder"] = os.fspath(default_download_dir())
    try:
        return Settings(**data).normalized()  # type: ignore[arg-type]
    except TypeError:
        return default_settings()


def ensure_api_token(settings: Settings,
                     path: str | os.PathLike[str] | None = None) -> Settings:
    """Give the settings a browser token, persisting it the first time.

    The token must survive restarts, otherwise the extension has to be re-paired on every
    launch.
    """
    if settings.api_token:
        return settings
    from amdownloader.app.local_api import new_token

    updated = replace(settings, api_token=new_token())
    try:
        save_settings(updated, path)
    except OSError:  # pragma: no cover - read-only profile
        pass
    return updated


def save_settings(settings: Settings, path: str | os.PathLike[str] | None = None) -> Path:
    """Atomically write *settings* as JSON and return the file path."""
    target = Path(path) if path is not None else config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(settings.normalized()), indent=2, ensure_ascii=False) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix="config-", suffix=".tmp",
                                             dir=os.fspath(target.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return target


__all__ = [
    "CONFIG_NAME",
    "MAX_CONCURRENT",
    "MAX_CONNS",
    "MIN_CONCURRENT",
    "MIN_CONNS",
    "Settings",
    "THEMES",
    "config_path",
    "default_settings",
    "load_settings",
    "save_settings",
]
