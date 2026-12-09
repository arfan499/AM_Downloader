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

from amdownloader.util import proxy as proxy_util
from amdownloader.util import secrets
from amdownloader.util.paths import appdata_dir, default_download_dir

CONFIG_NAME = "config.json"
THEMES = ("light", "dark", "auto")
#: Allowed values of ``Settings.auto_update``: "ask" prompts once when the update is
#: downloaded; "auto" installs by itself as soon as no download is transferring.
AUTO_UPDATE_MODES = ("ask", "auto")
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
    #: Proxy for downloads and updates: "" = auto, "direct" = never, else a canonical endpoint spec
    #: (http://, https://, socks4://, socks4a://, socks5:// — optionally with a username).
    #: Never contains a password; those live in :attr:`proxy_password`.
    proxy: str = ""
    #: Password for :attr:`proxy`, plaintext in memory, DPAPI-protected on disk by
    #: :func:`save_settings` (and unprotected again by :func:`load_settings`).
    proxy_password: str = ""
    #: Automatic self-update: "ask" = download silently, prompt once to restart;
    #: "auto" = download silently and restart by itself when no download is transferring.
    auto_update: str = "ask"

    def normalized(self) -> "Settings":
        """Return a copy with every field inside its legal range."""
        theme = self.theme if self.theme in THEMES else "light"
        folder = self.default_folder or os.fspath(default_download_dir())
        proxy, proxy_password = _normalize_proxy_pair(self.proxy, self.proxy_password)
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
            proxy=proxy,
            proxy_password=proxy_password,
            auto_update=_normalize_auto_update(self.auto_update),
        )


def _normalize_auto_update(value: object) -> str:
    """One of :data:`AUTO_UPDATE_MODES`; anything unrecognised falls back to ``"ask"`` so a
    hand-edited config can never silently enable an automatic restart."""
    text = str(value or "").strip().lower()
    return text if text in AUTO_UPDATE_MODES else "ask"


def _normalize_proxy(value: object) -> str:
    """Canonical storage form of the proxy field via :func:`amdownloader.util.proxy.normalise_spec`
    ("" = auto, "direct", or e.g. ``socks5://user@host:1080`` — never a password). A malformed
    spec is kept as typed: the dialog rejects it for the user, and a hand-edited config must
    not crash startup or destroy what the owner wrote."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return proxy_util.normalise_spec(text)
    except ValueError:
        return text


def _normalize_proxy_pair(setting: object, password: object) -> tuple[str, str]:
    """Return ``(proxy, proxy_password)`` both in their canonical in-memory shape.

    Rules: auto/direct never carry a password; a spec with an inline password keeps THAT
    password (the separate field is dropped) while the stored spec is canonicalised without
    it; a stored ``dpapi:`` value is unprotected here so everything in memory is plaintext,
    and :func:`save_settings` protects it again. A malformed spec degrades to kept-as-typed
    with its password preserved, matching :func:`_normalize_proxy`.
    """
    text = str(setting or "").strip()
    pw = secrets.unprotect(str(password or ""))
    canonical = _normalize_proxy(text)
    if canonical in ("", "direct"):
        return canonical, ""
    try:
        endpoint = proxy_util.parse_spec(text)
    except ValueError:
        return canonical, pw
    inline = getattr(endpoint, "password", None) or ""
    return canonical, (inline or pw)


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
    """Atomically write *settings* as JSON and return the file path.

    ``proxy_password`` is DPAPI-protected on the way to disk (per-user, silent); every other
    field is written verbatim. On a platform without DPAPI :func:`secrets.protect` passes the
    value through, which is no worse than the plaintext the file held before.
    """
    target = Path(path) if path is not None else config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload_dict = asdict(settings.normalized())
    payload_dict["proxy_password"] = secrets.protect(str(payload_dict.get("proxy_password") or ""))
    payload = json.dumps(payload_dict, indent=2, ensure_ascii=False) + "\n"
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
    "AUTO_UPDATE_MODES",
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
