"""User settings persisted as JSON in ``%LOCALAPPDATA%\\AMDownloader\\config.json``.

The file is optional: a missing or unreadable file yields sensible defaults instead of an
error, so a corrupt config can never stop the application from starting.  Values are
clamped on load, which also covers hand-edited files.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from urllib.parse import urlsplit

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
#: Upper bound for ``Settings.max_speed_kbps`` (0 means unlimited). 1_000_000 kB/s is ~1 GB/s,
#: far above any real link, so it only stops a hand-edited config asking for absurd throughput.
MAX_SPEED_KBPS = 1_000_000
#: Allowed values of ``Settings.on_queue_finish``. "nothing" is the safe default; the others run
#: a system action once when the queue drains. An unrecognised value normalises to "nothing".
QUEUE_ACTIONS = ("nothing", "sleep", "shutdown", "quit")
#: The only request headers a per-host profile may carry (feature: per-host referer, user
#: agent and cookies).  Any other key a hand-edited config contains is dropped.
PROFILE_KEYS = ("referer", "user_agent", "cookies")
#: Cap on the number of hosts in ``Settings.host_profiles``.
MAX_HOST_PROFILES = 200
#: Shape of a profile host key: a bare hostname or domain, no scheme, no port, no path.
_PROFILE_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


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
    #: Hard cap on aggregate download throughput in kB/s. 0 = unlimited. The engine stores this
    #: as bytes/s (``max_speed_kbps * 1024``), matching the CLI's ``--rate-limit``.
    max_speed_kbps: int = 0
    #: Play a sound and show a tray balloon when a download finishes (or the last active one fails).
    notify_on_finish: bool = True
    #: Action to run once the queue drains: one of :data:`QUEUE_ACTIONS`.
    on_queue_finish: str = "nothing"
    #: Per-host request profiles: host -> {referer, user_agent, cookies}.  Values are plaintext
    #: in memory; :func:`save_settings` DPAPI-protects each ``cookies`` entry on the way to disk
    #: (the same way :attr:`proxy_password` is protected) and :func:`load_settings` restores it.
    #: Only :data:`PROFILE_KEYS` survive :meth:`Settings.normalized`; a host matches a download
    #: exactly or as the longest dot-suffix (:func:`host_profile_for`).
    host_profiles: dict = field(default_factory=dict)
    #: Sort new downloads into ``<folder>\\<Category>`` subfolders by the final file extension.
    auto_organise: bool = False
    #: Last window geometry as Tk reports it, ``WIDTHxHEIGHT`` optionally followed by
    #: ``+X+Y``/``-X-Y`` offsets (a saved position on a monitor that no longer exists is
    #: rejected at apply time).  "" = never saved / unparseable, fall back to the computed
    #: default size.  Normalised by :func:`_normalize_geometry` so a hand-edited config can
    #: never make the window unopenable.
    window_geometry: str = ""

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
            max_speed_kbps=_clamp(self.max_speed_kbps, 0, MAX_SPEED_KBPS, 0),
            notify_on_finish=bool(self.notify_on_finish),
            on_queue_finish=_normalize_queue_action(self.on_queue_finish),
            host_profiles=_normalize_host_profiles(self.host_profiles),
            auto_organise=bool(self.auto_organise),
            window_geometry=_normalize_geometry(self.window_geometry),
        )


#: Accepted shapes of ``Settings.window_geometry``: ``WIDTHxHEIGHT`` (1-4 digits each) with an
#: optional ``[+-]OFFSET`` position (allowing a negative value for right/bottom-of-screen
#: anchoring).  Anything else - a hand-edited string, a stray list - normalises to "".
_GEOMETRY_RE = re.compile(r"^\d{1,4}x\d{1,4}([+-]-?\d{1,5}){0,2}$")


def _normalize_geometry(value: object) -> str:
    """Return *value* when it is a safe geometry string, else ``""``.

    Only the SHAPE is checked here (never the numbers), because a malformed or absurd value
    from a hand-edited ``config.json`` must fall back to the default size rather than be
    trusted into ``root.geometry`` and hide the window off-screen or make it unresizable.
    """
    text = str(value or "").strip()
    return text if _GEOMETRY_RE.match(text) else ""


def _normalize_queue_action(value: object) -> str:
    """One of :data:`QUEUE_ACTIONS`; anything unrecognised falls back to ``"nothing"`` so a
    hand-edited config can never silently put the machine to sleep or shut it down."""
    text = str(value or "").strip().lower()
    return text if text in QUEUE_ACTIONS else "nothing"


def valid_profile_host(host: str) -> bool:
    """True when *host* (a raw user-typed value) is usable as a profile key: a bare lowercase
    hostname or domain after stripping - no scheme, port, path or spaces."""
    name = (host or "").strip().lower()
    if not name or ":" in name or not _PROFILE_HOST_RE.match(name):
        return False
    return urlsplit(f"//{name}").hostname == name


def _normalize_host_profiles(value: object) -> dict[str, dict[str, str]]:
    """Clean ``host_profiles`` for use: lowercase hostname keys, only :data:`PROFILE_KEYS` with
    non-empty string values, no ports or paths, at most :data:`MAX_HOST_PROFILES` hosts.

    A host whose every value was dropped is dropped too, so a garbage entry from a hand-edited
    config can never reach the request headers of a download.
    """
    if not isinstance(value, dict):
        return {}
    profiles: dict[str, dict[str, str]] = {}
    for key, entry in value.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        host = key.strip().lower()
        if not host or ":" in host or not _PROFILE_HOST_RE.match(host):
            continue
        if urlsplit(f"//{host}").hostname != host:  # rejects trailing dots and other oddities
            continue
        if host in profiles:  # case-collision in a hand-edited file: first entry wins
            continue
        headers = {}
        for name, header in entry.items():
            if name in PROFILE_KEYS and isinstance(header, str) and header.strip():
                headers[name] = header.strip()
        if headers:
            profiles[host] = headers
            if len(profiles) >= MAX_HOST_PROFILES:
                break
    return profiles


def host_profile_for(profiles: dict[str, dict[str, str]] | None,
                     host: str) -> dict[str, str]:
    """Return a copy of the profile that applies to *host*: exact match if present, otherwise
    the LONGEST dot-suffix (``example.com`` matches ``cdn.example.com``).  Empty when none.

    Pure helper shared by the controller (request headers) and the tests; *profiles* is never
    mutated, so callers cannot accidentally edit the settings map through the result.
    """
    if not profiles or not isinstance(host, str):
        return {}
    name = host.strip().lower().rstrip(".")
    if not name:
        return {}
    profile = profiles.get(name)
    if profile is None:
        rest = name
        dot = rest.find(".")
        while dot > 0 and profile is None:  # drop leading labels: cdn.example.com -> example.com
            rest = rest[dot + 1:]
            profile = profiles.get(rest)
            dot = rest.find(".")
    return dict(profile) if profile else {}


#: Subfolder names used by :func:`organise_folder`, keyed by lower-case final extension.
#: Extensions are compared case-insensitively; anything unmatched lands in ``Other``.
ORGANISE_CATEGORIES = {
    "Video": {"mp4", "mkv", "avi", "mov", "webm", "m4v", "ts"},
    "Audio": {"mp3", "flac", "wav", "aac", "ogg", "m4a"},
    "Archives": {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso"},
    "Documents": {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "epub", "mobi", "txt"},
    "Programs": {"exe", "msi", "msix", "apk", "dmg", "pkg", "deb", "rpm"},
}
ORGANISE_OTHER = "Other"


def organise_folder(filename: str, base_folder: str, enabled: bool) -> str:
    """Return the folder a finished download belongs in: ``<base_folder>\\<Category>`` when
    *enabled*, otherwise *base_folder* unchanged.

    The category comes from the extension of the FINAL *filename* (never the URL: a query
    string's dots would misfile the download), compared case-insensitively through
    :data:`ORGANISE_CATEGORIES`; unknown and missing extensions go to ``Other``  (feature:
    auto-organise).  Pure path maths - it never touches the filesystem; the caller creates
    the folder.  *base_folder* is passed through :class:`pathlib.Path` so the platform
    separator is correct.
    """
    if not enabled:
        return base_folder
    suffix = Path(str(filename or "")).suffix.lower().lstrip(".")
    category = ORGANISE_OTHER
    for name, extensions in ORGANISE_CATEGORIES.items():
        if suffix in extensions:
            category = name
            break
    return os.fspath(Path(base_folder) / category)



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
    # Cookie values were protected by save_settings; back to plaintext in memory, the same
    # contract as proxy_password.  A plaintext (hand-written) value passes through unprotect.
    raw_profiles = data.get("host_profiles")
    if isinstance(raw_profiles, dict):
        profiles = {}
        for host, entry in raw_profiles.items():
            if isinstance(entry, dict) and isinstance(entry.get("cookies"), str):
                entry = {**entry, "cookies": secrets.unprotect(entry["cookies"])}
            profiles[host] = entry
        data["host_profiles"] = profiles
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
    # Cookie strings in per-host profiles are credentials too: protected exactly like the
    # proxy password, so config.json never holds one in readable form.
    profiles = payload_dict.get("host_profiles")
    if isinstance(profiles, dict):
        for entry in profiles.values():
            if isinstance(entry, dict) and isinstance(entry.get("cookies"), str):
                entry["cookies"] = secrets.protect(entry["cookies"])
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
    "MAX_HOST_PROFILES",
    "MAX_SPEED_KBPS",
    "ORGANISE_CATEGORIES",
    "ORGANISE_OTHER",
    "PROFILE_KEYS",
    "QUEUE_ACTIONS",
    "Settings",
    "THEMES",
    "config_path",
    "default_settings",
    "host_profile_for",
    "load_settings",
    "organise_folder",
    "save_settings",
    "valid_profile_host",
]
