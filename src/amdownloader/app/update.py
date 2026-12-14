"""Update checking and self-update.

Two shapes exist and both are handled:

* **portable** - one exe. The update swaps the file: the running image is renamed to
  ``.old``, the download is moved into place, and the new exe is started.
* **installed** - ``%LOCALAPPDATA%\\Programs\\AMDownloader``. The update downloads the
  release ``setup.zip`` and re-runs its installer, which replaces the folder.

Windows will not let a running exe be overwritten, so the swap is done by a short helper
script that waits for this process to exit. That helper is the only moving part; everything
else here is pure and testable.

The download itself is resumable and route-fault-tolerant. On the owner's machine the API
host answers fine but a *direct* socket to the release CDN never connects (``WinError
10060``); a local proxy on the same machine does. :func:`download` therefore resolves a
route (:func:`resolve_proxy`), retries that route with resume/backoff, and on exhaustion
fails over once to the alternative route (direct <-> proxy) before giving up. The whole
transfer never touches Tk: callers run it on a worker thread and pass ``progress`` /
``cancel``.

Proxy kinds: HTTP/HTTPS proxies are CONNECT-tunnelled through :mod:`http.client`; SOCKS4,
SOCKS4a and SOCKS5 proxies are dialled through :mod:`amdownloader.util.proxy`, and a socks
route never falls back to a direct connection (the proxy *is* the user's only path out).
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from amdownloader import __version__
from amdownloader.engine.httpc import proxy_from_env
from amdownloader.util import proxy as proxy_util
from amdownloader.util import secrets
from amdownloader.util.paths import appdata_dir
from amdownloader.util.urlutil import resolve_redirect, split_url, strip_credentials

# ``ProxyError`` is this module's name for the util.proxy failure: the endpoint could not
# be parsed, or the proxy refused or could not be reached. It subclasses OSError, so the
# transport treats it as a connect failure and fails over.
ProxyError = proxy_util.ProxyError

RELEASES_API = "https://api.github.com/repos/arfan499/AM_Downloader/releases/latest"
USER_AGENT = f"AMDownloader/{__version__}"

# --- download tuning ---------------------------------------------------------------
READ_CHUNK = 256 * 1024
CONNECT_TIMEOUT = 10.0     # short: a route that cannot connect should fail over fast
STALL_TIMEOUT = 30.0       # per-read timeout; a 20 MB file gets a budget, not one clock
MAX_ATTEMPTS = 6           # attempts against a route that has connected at least once
MAX_CONNECT_ATTEMPTS = 2   # attempts against a route that has never connected
BACKOFF_BASE = 0.5
BACKOFF_CAP = 8.0
MAX_REDIRECTS = 10
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)")

#: The literal setting values the proxy field understands besides a URL.
PROXY_AUTO = ""
PROXY_DIRECT = "direct"


@dataclass(frozen=True, slots=True)
class Release:
    """What the update check found."""

    version: str
    page_url: str
    portable_url: str | None
    setup_url: str | None
    notes: str = ""

    @property
    def is_newer(self) -> bool:
        return is_newer(self.version, __version__)


# --------------------------------------------------------------------------- errors


class UpdateDownloadError(RuntimeError):
    """Base class for a failed self-update download.

    ``phase`` says *what* went wrong so the GUI can pick a human sentence and never has to
    show the raw exception as the headline:

    * ``connect``    - no socket could be established to any route (proxy/firewall/offline)
    * ``transfer``   - a connection was made but the body did not complete
    * ``size``       - the file finished but its size did not match the server's length
    * ``cancelled``  - the user (or a shutdown) aborted it
    * ``http``       - the server answered with a hard HTTP error (404, 403, ...)
    """

    phase = "transfer"

    def __init__(self, message: str, *, phase: str | None = None,
                 url: str | None = None) -> None:
        super().__init__(message)
        if phase is not None:
            self.phase = phase
        self.url = url


class UpdateConnectError(UpdateDownloadError):
    phase = "connect"


class UpdateTransferError(UpdateDownloadError):
    phase = "transfer"


class UpdateSizeError(UpdateDownloadError):
    phase = "size"


class UpdateCancelled(UpdateDownloadError):
    phase = "cancelled"


class UpdatePermanentError(UpdateDownloadError):
    phase = "http"


# --------------------------------------------------------------------------- versions


def parse_version(text: str) -> tuple[int, ...]:
    """``v0.2.0`` -> ``(0, 2, 0)``; anything unparsable counts as ``(0,)``."""
    cleaned = (text or "").strip().lstrip("vV")
    parts: list[int] = []
    for piece in cleaned.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) or (0,)


def is_newer(candidate: str, current: str) -> bool:
    """True when *candidate* is a higher version than *current*."""
    return parse_version(candidate) > parse_version(current)


def _pick_asset(assets: list[dict], suffix: str) -> str | None:
    for asset in assets:
        name = str(asset.get("name", ""))
        if name.endswith(suffix):
            return str(asset.get("browser_download_url") or "") or None
    return None


def parse_release(payload: dict) -> Release:
    """Turn a GitHub release JSON object into :class:`Release` (pure)."""
    assets = payload.get("assets") or []
    return Release(
        version=str(payload.get("tag_name") or ""),
        page_url=str(payload.get("html_url") or ""),
        portable_url=_pick_asset(assets, "portable.exe"),
        setup_url=_pick_asset(assets, "setup.zip"),
        notes=str(payload.get("body") or "")[:2000],
    )


def _opener_for(proxy: proxy_util.ProxyEndpoint | None) -> urllib.request.OpenerDirector:
    """A urllib opener that dials *proxy* through the shared proxy layer, or bypasses everything.

    The API check is a small one-shot request, so urllib is fine here — but it must not
    re-implement proxy dialling: :func:`amdownloader.util.proxy.opener_for` gives the same
    CONNECT-tunnelled HTTP proxy behaviour as the raw transport below (and the same
    proxy-bypass for ``no_proxy`` hosts), and for a socks endpoint it routes the sockets
    through the same ``socket.socket`` subclass :meth:`transport_fetch` uses.
    """
    if proxy is None:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return proxy_util.opener_for(proxy)


def check(timeout: float = 10.0, proxy_setting: str = "",
          environ: Mapping[str, str] | None = None,
          proxy_password: str = "") -> Release | None:
    """Ask GitHub for the latest release. Returns None when offline or rate-limited.

    ``proxy_setting``/``proxy_password`` are the persisted proxy fields, the password already
    unprotected by the settings load (or a ``dpapi:`` value, unprotected here).
    """
    request = urllib.request.Request(RELEASES_API, headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with _opener_for(resolve_proxy(RELEASES_API, proxy_setting, environ,
                                       secrets.unprotect(proxy_password))).open(
                request, timeout=timeout) as response:
            return parse_release(json.loads(response.read().decode("utf-8")))
    except Exception:
        return None


def is_portable() -> bool:
    """A one-file build has no ``_internal`` folder beside it."""
    if not getattr(sys, "frozen", False):
        return False
    return not (Path(sys.executable).parent / "_internal").exists()


def install_dir() -> Path | None:
    """The install folder when this copy lives where install.ps1 puts it."""
    if not getattr(sys, "frozen", False):
        return None
    candidate = Path(sys.executable).parent
    expected = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "AMDownloader"
    return candidate if candidate == expected else None


# --------------------------------------------------------------------------- proxy


def _first_proxy_host(server: str) -> str | None:
    """The first usable ``host:port`` from a WinINET ``ProxyServer`` value.

    WinINET stores either ``host:port`` or a per-protocol list such as
    ``http=1.2.3.4:80;https=1.2.3.4:80``. The update path speaks only HTTP-proxy CONNECT,
    so the per-protocol entries are ignored and the first plain entry (or the first
    ``http=`` entry) wins.
    """
    server = (server or "").strip()
    if not server:
        return None
    for piece in server.replace(";", ",").split(","):
        entry = piece.strip()
        if not entry:
            continue
        if "=" in entry:
            scheme, _, value = entry.partition("=")
            if scheme.strip().lower() not in ("http", "https", "all", "*"):
                continue
            entry = value.strip()
            if not entry:
                continue
        return entry
    return None


def _read_wininet() -> tuple[bool, str | None]:
    """Return ``(proxy_enabled, proxy_server)`` from HKCU Internet Settings.

    Non-Windows (and any registry failure) reads as ``(False, None)`` so this import-safety
    guard keeps the module usable everywhere while the real value drives the Windows case.
    """
    if not sys.platform.startswith("win"):
        return False, None
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
    except OSError:
        return False, None
    try:
        try:
            enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
        except OSError:
            enable = 0
        try:
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        except OSError:
            server = None
    finally:
        winreg.CloseKey(key)
    return bool(int(enable or 0)), (str(server).strip() if server else None)


def _wininet_proxy(*, ignore_enable: bool = False) -> proxy_util.ProxyEndpoint | None:
    """The Windows system proxy as an HTTP endpoint, or None.

    ``ignore_enable`` reads ``ProxyServer`` even when ``ProxyEnable`` is 0. The primary
    resolution honours the flag (an explicitly disabled proxy is not a proxy); the fallback
    discovery ignores it, because a disabled system proxy is exactly the route that saves a
    user whose direct path to the CDN is blocked. WinINET stores no credentials, so the
    endpoint is anonymous.
    """
    enabled, server = _read_wininet()
    if not server:
        return None
    if not enabled and not ignore_enable:
        return None
    host = _first_proxy_host(server)
    if not host:
        return None
    try:
        return proxy_util.parse_spec(host)
    except ValueError:
        return None


def _endpoint_from_httpc(config: object) -> proxy_util.ProxyEndpoint | None:
    """Coerce whatever :func:`proxy_from_env` hands back into a :class:`ProxyEndpoint`.

    The engine's env resolution still returns ``httpc.ProxyConfig`` (host, port, a raw
    ``Basic <b64>`` auth header). The update path speaks :mod:`amdownloader.util.proxy`
    endpoints, so decode the header back into credentials here; anything already an endpoint
    (or ``None``) passes through untouched, which also keeps the function honest if the
    engine migrates later.
    """
    if config is None or isinstance(config, proxy_util.ProxyEndpoint):
        return config  # type: ignore[return-value]
    header = getattr(config, "auth_header", None)
    username: str | None = None
    password: str | None = None
    if isinstance(header, str) and header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8", "strict")
        except (ValueError, UnicodeDecodeError):
            decoded = ""
        if decoded:
            username, _, password = decoded.partition(":")
            username = username or None
    return proxy_util.ProxyEndpoint(
        kind="http",
        host=str(getattr(config, "host", "")),
        port=int(getattr(config, "port", 0) or 0),
        username=username,
        password=password,
    )


def _setting_mode(setting: str, proxy_password: str = "") -> object:
    """Interpret the persisted proxy field -> ``"auto"``, ``"direct"`` or a ProxyEndpoint.

    *proxy_password* is the separately stored (encrypted at rest) password: it is applied to
    the parsed endpoint only when the spec itself carries no password, so an inline
    ``socks5://u:p@host`` always wins over the stored field. A malformed explicit value
    degrades to auto rather than crashing the update path; the settings dialog is the place
    that rejects it for the user with a clear message.
    """
    text = (setting or "").strip()
    if not text:
        return "auto"
    if text.lower() in (PROXY_DIRECT, "none"):
        return "direct"
    # A proxy endpoint never contains whitespace; reject junk here so a hand-edited config
    # falls back to auto instead of trying to dial a nonsense host.
    if any(character.isspace() for character in text):
        return "auto"
    try:
        endpoint = proxy_util.parse_spec(text)
    except ValueError:
        return "auto"
    if endpoint is proxy_util.DIRECT:
        return "direct"
    if proxy_password and endpoint is not None and endpoint.username is not None \
            and not endpoint.password:
        endpoint = proxy_util.ProxyEndpoint(
            kind=endpoint.kind, host=endpoint.host, port=endpoint.port,
            username=endpoint.username, password=proxy_password)
    return endpoint


def resolve_proxy(url: str, setting: str = "",
                  environ: Mapping[str, str] | None = None,
                  proxy_password: str = "") -> proxy_util.ProxyEndpoint | None:
    """The proxy to *try first* for *url*, resolved as explicit > env > WinINET > direct.

    ``setting`` is the persisted field (""=auto, "direct"=never, or a proxy URL) and
    ``proxy_password`` its separately stored password. Returns None for a direct route.
    """
    mode = _setting_mode(setting, proxy_password)
    if mode == "direct":
        return None
    if isinstance(mode, proxy_util.ProxyEndpoint):
        return mode
    env_proxy = _endpoint_from_httpc(proxy_from_env(url, environ))
    if env_proxy is not None:
        return env_proxy
    return _wininet_proxy()


def routes_for(url: str, setting: str = "",
               environ: Mapping[str, str] | None = None,
               proxy_password: str = "") -> list[proxy_util.ProxyEndpoint | None]:
    """The ordered routes to attempt: the resolved route then one alternative.

    * explicit proxy URL -> proxy then direct, except a socks-kind proxy, which gets *only*
      the proxy route: a socks user's machine often has no direct path at all, and a direct
      fallback there silently leaks the request the proxy was meant to carry.
    * explicit ``direct`` -> direct only (the user's choice is honoured, no sneaky fallback)
    * auto -> primary (env / WinINET-enabled / direct) then the alternative. When auto
      resolved to direct, the alternative is the WinINET ``ProxyServer`` even if disabled,
      which is the machine the owner reported: blocked direct CDN, a local proxy works.
    """
    mode = _setting_mode(setting, proxy_password)
    if mode == "direct":
        return [None]
    if isinstance(mode, proxy_util.ProxyEndpoint):
        if mode.kind != "http":
            return [mode]
        return _dedupe([mode, None])
    primary = _endpoint_from_httpc(proxy_from_env(url, environ)) or _wininet_proxy()
    if primary is not None:
        return _dedupe([primary, None])
    fallback = _wininet_proxy(ignore_enable=True)
    return _dedupe([None, fallback]) if fallback is not None else [None]


def _dedupe(items: list[proxy_util.ProxyEndpoint | None]
            ) -> list[proxy_util.ProxyEndpoint | None]:
    seen: list[proxy_util.ProxyEndpoint | None] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


def _route_label(proxy: proxy_util.ProxyEndpoint | None) -> str:
    """A password-free description of a route for status text and logs.

    ``display`` is ``kind://host:port`` with no userinfo, so credentials (username included)
    can never leak into an error message or the update log.
    """
    if proxy is None:
        return "direct"
    return proxy.display


def redact_proxy_url(url: str) -> str:
    """Strip any password from a proxy URL before it reaches a log or message."""
    try:
        return strip_credentials(url)
    except (ValueError, AttributeError):
        return "<proxy>"


def validate_proxy_setting(setting: str) -> str | None:
    """Return None when *setting* is a usable proxy field, else a short reason.

    Empty (auto), ``direct``/``none``, and any spec :mod:`amdownloader.util.proxy`
    understands (http, https, socks4, socks4a, socks5, optionally with credentials) are
    valid. The settings dialog calls this to reject bad input before saving; the download
    path itself treats a bad value as auto, so this never blocks a running app. The reason
    never repeats a password the user typed into a URL.
    """
    text = (setting or "").strip()
    if not text or text.lower() in (PROXY_DIRECT, "none"):
        return None
    if any(character.isspace() for character in text):
        return "proxy must not contain spaces"
    try:
        proxy_util.parse_spec(text)
    except ValueError as exc:
        return f"Invalid proxy: {exc}"
    return None


# --------------------------------------------------------------------------- transport


class _StreamResponse:
    """A minimal streamed response over an :mod:`http.client` connection.

    The update download needs three things urllib's high-level API does not give cleanly:
    a *separate* short connect timeout and per-read stall timeout, a status code it can act
    on without raising on 206/302, and an explicit ``close`` that releases the socket. This
    is that thin layer; redirects are followed here so the caller sees one final response.
    """

    def __init__(self, conn: http.client.HTTPConnection, raw: http.client.HTTPResponse,
                 url: str) -> None:
        self._conn = conn
        self._raw = raw
        self.url = url
        self.status = raw.status
        self.headers = raw.headers

    def header(self, name: str, default: str | None = None) -> str | None:
        value = self.headers.get(name)
        return default if value is None else value

    @property
    def length(self) -> int | None:
        value = self.header("Content-Length")
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    def total(self) -> int | None:
        """Full resource size: from Content-Range on 206, else Content-Length."""
        match = _CONTENT_RANGE_RE.match((self.header("Content-Range") or "").strip())
        if match and match.group(3) != "*":
            return int(match.group(3))
        return self.length

    def range_start(self) -> int | None:
        match = _CONTENT_RANGE_RE.match((self.header("Content-Range") or "").strip())
        return int(match.group(1)) if match else None

    def read(self, amount: int = READ_CHUNK) -> bytes:
        return self._raw.read(amount)

    def close(self) -> None:
        try:
            self._raw.close()
        except (http.client.HTTPException, OSError):
            pass
        try:
            self._conn.close()
        except OSError:
            pass


Transport = Callable[..., _StreamResponse]


def _open_connection(parts, proxy: proxy_util.ProxyEndpoint | None,
                    ssl_context: ssl.SSLContext,
                    connect_timeout: float, stall_timeout: float) -> http.client.HTTPConnection:
    """Open and connect one socket honouring *proxy*, with a short connect then a stall read
    timeout.

    An ``http``-kind endpoint CONNECT-tunnels through :mod:`http.client` (mirrors
    :mod:`amdownloader.engine.httpc` without the keep-alive state machine, which a one-shot
    download does not need). Every other kind (https proxy, socks4, socks4a, socks5) is dialled
    by :func:`amdownloader.util.proxy.tunneled_connection`, which performs the SOCKS handshake
    and wraps TLS around the tunnel with the ORIGIN host as SNI.
    """
    if proxy is not None and proxy.kind != "http":
        conn = proxy_util.tunneled_connection(parts, proxy, timeout=connect_timeout,
                                              ssl_context=ssl_context)
    elif parts.scheme == "https":
        if proxy is not None:
            conn = http.client.HTTPSConnection(proxy.host, proxy.port,
                                               timeout=connect_timeout, context=ssl_context)
            auth = proxy.auth_header
            conn.set_tunnel(parts.host, parts.port,
                            headers={"Proxy-Authorization": auth} if auth else {})
        else:
            conn = http.client.HTTPSConnection(parts.host, parts.port,
                                               timeout=connect_timeout, context=ssl_context)
    elif proxy is not None:
        conn = http.client.HTTPConnection(proxy.host, proxy.port, timeout=connect_timeout)
    else:
        conn = http.client.HTTPConnection(parts.host, parts.port, timeout=connect_timeout)
    try:
        conn.connect()
    except BaseException:
        try:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                sock.close()
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass
        raise
    if conn.sock is not None:
        try:
            conn.sock.settimeout(stall_timeout)
        except OSError:
            pass
    return conn


def _request_target(parts, proxy: proxy_util.ProxyEndpoint | None) -> str:
    """Absolute-form only for a plain HTTP proxy forwarding an http:// request; otherwise
    origin-form — a tunnel (CONNECT or SOCKS) already points at the destination."""
    if proxy is not None and proxy.kind == "http" and parts.scheme == "http":
        return parts.absolute()
    return parts.request_target


def _is_connect_failure(exc: BaseException) -> bool:
    """True when *exc* means the socket was never usable (so the route should be swapped)."""
    if isinstance(exc, ProxyError):
        # The SOCKS/CONNECT handshake failed (dead proxy, refused, bad credentials): the
        # route never carried a byte, so it is a connect failure even without an errno.
        return True
    if isinstance(exc, (ConnectionRefusedError, socket.timeout, TimeoutError)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (ConnectionRefusedError, socket.timeout, TimeoutError, OSError)):
            return _is_connect_failure(reason) if not isinstance(reason, OSError) else True
        return isinstance(reason, OSError) and not isinstance(reason, ConnectionResetError)
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return False
    if isinstance(exc, ssl.SSLError):
        return False
    if isinstance(exc, OSError):
        # WinError 10060 (timed out) / 10061 (refused) surface as plain OSError through
        # some urllib/http.client paths; treat a fresh socket error as connect failure.
        return getattr(exc, "errno", None) in (10060, 10061, 110, 111, 113)
    return False


def transport_fetch(url: str, *, proxy: proxy_util.ProxyEndpoint | None = None,
                    method: str = "GET",
                    headers: Mapping[str, str] | None = None,
                    connect_timeout: float = CONNECT_TIMEOUT,
                    stall_timeout: float = STALL_TIMEOUT,
                    ssl_context: ssl.SSLContext | None = None,
                    cancel: threading.Event | None = None,
                    redirect_limit: int = MAX_REDIRECTS) -> _StreamResponse:
    """One HTTP GET following redirects, returning the final streamed response.

    Raises :class:`UpdateConnectError` when a socket could not be established (fail the
    route), :class:`UpdateTransferError` when a connected request died mid-flight, and
    :class:`UpdatePermanentError` for a hard HTTP/redirect error. ``Accept-Encoding`` is
    forced to ``identity`` so byte offsets line up with the file on disk.
    """
    base = dict(headers or {})
    base.setdefault("User-Agent", USER_AGENT)
    base["Accept-Encoding"] = "identity"
    context = ssl_context or ssl.create_default_context()
    current = url
    for hop in range(redirect_limit + 1):
        if cancel is not None and cancel.is_set():
            raise UpdateCancelled("download cancelled")
        try:
            parts = split_url(current)
        except ValueError as exc:
            raise UpdatePermanentError(f"bad URL: {exc}", url=current) from exc
        try:
            conn = _open_connection(parts, proxy, context, connect_timeout, stall_timeout)
        except BaseException as exc:
            if isinstance(exc, UpdateDownloadError):
                raise
            if _is_connect_failure(exc):
                raise UpdateConnectError(
                    f"could not connect to {parts.host}:{parts.port} "
                    f"({_route_label(proxy)}): {exc}", url=current) from exc
            raise UpdateTransferError(f"socket error to {parts.host}: {exc}", url=current) from exc
        try:
            conn.request(method, _request_target(parts, proxy), headers=base)
            raw = conn.getresponse()
        except (http.client.HTTPException, OSError) as exc:
            try:
                conn.close()
            except OSError:
                pass
            raise UpdateTransferError(f"request to {parts.host} failed: {exc}",
                                      url=current) from exc
        response = _StreamResponse(conn, raw, current)
        if response.status in REDIRECT_STATUSES:
            location = response.header("Location")
            response.close()
            if not location:
                raise UpdatePermanentError(f"HTTP {response.status} without Location", url=current)
            if hop >= redirect_limit:
                raise UpdatePermanentError(f"too many redirects from {url}", url=current)
            try:
                current = resolve_redirect(current, location)
            except ValueError as exc:
                raise UpdatePermanentError(f"bad redirect from {current}: {exc}",
                                           url=current) from exc
            continue
        return response
    raise UpdatePermanentError(f"too many redirects from {url}", url=url)  # pragma: no cover


def _classify_status(response: _StreamResponse) -> None:
    status = response.status
    if status in (200, 206):
        return
    if status in (401, 403):
        raise UpdatePermanentError(f"HTTP {status} from {response.url}", url=response.url)
    if status in (404, 410):
        raise UpdatePermanentError(f"HTTP {status} - the update file is gone", url=response.url)
    if 500 <= status < 600:
        raise UpdateTransferError(f"HTTP {status} from {response.url}", url=response.url)
    raise UpdatePermanentError(f"unexpected HTTP {status} from {response.url}", url=response.url)


def _stream_to_file(response: _StreamResponse, destination: Path, *, offset: int,
                    end: int | None, progress: Callable[[int, int | None], None] | None,
                    cancel: threading.Event | None) -> int | None:
    """Append/stream the body to *destination*; returns the expected total size when known.

    ``offset`` is how many bytes are already on disk. A 206 continues the file; a 200 means
    the server ignored our Range (or we asked for the whole file) so the download restarts
    from zero. Early end-of-file raises :class:`UpdateTransferError` so the caller retries
    and resumes from the new high-water mark.
    """
    _classify_status(response)
    if response.status == 206 and response.range_start() is not None \
            and response.range_start() != offset:
        raise UpdateSizeError(
            f"partial file does not match the server (asked from {offset}, "
            f"got range starting {response.range_start()})", url=response.url)
    if response.status == 206:
        base, mode = offset, "ab"
    else:  # 200: restart from zero
        base, mode = 0, "wb"
    total = response.total()
    target = end if end is not None else total
    written = base
    with open(destination, mode) as handle:
        while True:
            if cancel is not None and cancel.is_set():
                raise UpdateCancelled("download cancelled")
            try:
                chunk = response.read(READ_CHUNK)
            except (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException) as exc:
                raise UpdateTransferError(
                    f"transfer stalled after {written} bytes: {exc}", url=response.url) from exc
            if not chunk:
                break
            if target is not None and written + len(chunk) > target:
                chunk = chunk[:target - written]
            handle.write(chunk)
            written += len(chunk)
            if progress is not None:
                progress(min(written, target) if target is not None else written, target)
            if target is not None and written >= target:
                break
    if target is not None and written < target:
        raise UpdateTransferError(
            f"connection closed after {written} of {target} bytes", url=response.url)
    return total


def _backoff_sleep(sleep: Callable[[float], None], attempt: int, base: float,
                   cap: float) -> None:
    sleep(min(cap, base * (2 ** max(0, attempt - 1))))


def _attempt_route(url: str, destination: Path, *, proxy: proxy_util.ProxyEndpoint | None,
                   transport: Transport, progress: Callable[[int, int | None], None] | None,
                   cancel: threading.Event | None, end: int | None,
                   connect_timeout: float, stall_timeout: float,
                   max_attempts: int, connect_attempts: int, ssl_context: ssl.SSLContext | None,
                   sleep: Callable[[float], None], base: float, cap: float) -> None:
    """Download via one route with resume + retry. Raises on failure so the caller fails over."""
    connected_once = False
    attempts = 0
    last_error: UpdateDownloadError | None = None
    while True:
        if cancel is not None and cancel.is_set():
            raise UpdateCancelled("download cancelled")
        offset = destination.stat().st_size if destination.exists() else 0
        if end is not None and offset >= end:
            return
        if not connected_once and attempts >= connect_attempts:
            raise last_error or UpdateConnectError(
                f"could not connect via {_route_label(proxy)}", url=url)
        if attempts >= max_attempts:
            raise last_error or UpdateTransferError(
                f"download failed via {_route_label(proxy)}", url=url)
        attempts += 1
        headers: dict[str, str] = {"User-Agent": USER_AGENT}
        if offset > 0 or end is not None:
            last_byte = (end - 1) if end is not None else None
            headers["Range"] = (f"bytes={offset}-{last_byte}" if last_byte is not None
                                else f"bytes={offset}-")
        try:
            response = transport(url, proxy=proxy, method="GET", headers=headers,
                                 connect_timeout=connect_timeout, stall_timeout=stall_timeout,
                                 ssl_context=ssl_context, cancel=cancel)
        except UpdateConnectError as exc:
            connected_once = False
            last_error = exc
            _backoff_sleep(sleep, attempts, base, cap)
            continue
        except UpdateCancelled:
            raise
        except UpdatePermanentError:
            raise
        except UpdateDownloadError as exc:
            connected_once = True
            last_error = exc
            _backoff_sleep(sleep, attempts, base, cap)
            continue
        connected_once = True
        try:
            total = _stream_to_file(response, destination, offset=offset, end=end,
                                    progress=progress, cancel=cancel)
        except UpdateCancelled:
            raise
        except UpdateSizeError:
            raise
        except UpdatePermanentError:
            raise
        except UpdateDownloadError as exc:
            last_error = exc
            _backoff_sleep(sleep, attempts, base, cap)
            continue
        finally:
            response.close()
        expected = end if end is not None else total
        size = destination.stat().st_size
        if expected is not None and size != expected:
            raise UpdateSizeError(
                f"downloaded {size} bytes but expected {expected}", url=url)
        if progress is not None:
            progress(size, expected)
        return


def _combine_failures(failures: list[tuple[proxy_util.ProxyEndpoint | None,
                                           UpdateDownloadError]]) -> UpdateDownloadError:
    phases = {error.phase for _, error in failures}
    detail = "; ".join(f"{_route_label(route)}: {error}" for route, error in failures)
    if failures and all(route is not None for route, _ in failures):
        # A socks-only route set never tries direct, so say so: "it also failed directly"
        # would be a lie, and the user needs to know the proxy is the only path attempted.
        detail += " (no direct route was attempted)"
    if "connect" in phases:
        return UpdateConnectError(detail)
    if "size" in phases:
        return UpdateSizeError(detail)
    return UpdateTransferError(detail)


def download(url: str, destination: Path, *, proxy_setting: str = "",
             environ: Mapping[str, str] | None = None,
             proxy_password: str = "",
             progress: Callable[[int, int | None], None] | None = None,
             cancel: threading.Event | None = None,
             end: int | None = None,
             connect_timeout: float = CONNECT_TIMEOUT,
             stall_timeout: float = STALL_TIMEOUT,
             max_attempts: int = MAX_ATTEMPTS,
             connect_attempts: int = MAX_CONNECT_ATTEMPTS,
             transport: Transport = transport_fetch,
             ssl_context: ssl.SSLContext | None = None,
             sleep: Callable[[float], None] = time.sleep,
             timeout: float | None = None) -> Path:
    """Download *url* to *destination*, resumable, retrying and route-fault-tolerant.

    Routes come from :func:`routes_for`; each is tried with resume/backoff and on exhaustion
    the next route is tried once before the combined failure is raised. ``progress`` receives
    ``(bytes_done, total_or_None)`` on the calling thread; ``cancel`` is an
    :class:`threading.Event` checked between reads. ``end`` requests only the first *end*
    bytes (used by the bounded live smoke and by tests). ``timeout`` is accepted for the old
    single-shot signature and maps to the per-read stall timeout. ``proxy_password`` is the
    separately stored password for ``proxy_setting`` (plaintext, or a ``dpapi:`` protected
    value, which is unprotected here).
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if timeout is not None:
        stall_timeout = timeout
    proxy_password = secrets.unprotect(proxy_password)
    failures: list[tuple[proxy_util.ProxyEndpoint | None, UpdateDownloadError]] = []
    for route in routes_for(url, proxy_setting, environ, proxy_password):
        try:
            _attempt_route(url, destination, proxy=route, transport=transport,
                           progress=progress, cancel=cancel, end=end,
                           connect_timeout=connect_timeout, stall_timeout=stall_timeout,
                           max_attempts=max_attempts, connect_attempts=connect_attempts,
                           ssl_context=ssl_context, sleep=sleep, base=BACKOFF_BASE, cap=BACKOFF_CAP)
            return destination
        except (UpdateCancelled, UpdatePermanentError):
            raise
        except UpdateDownloadError as exc:
            failures.append((route, exc))
    raise _combine_failures(failures)


#: Where the swap helper writes its transcript; the startup marker lives beside the config.
LOG_NAME = "update.log"
PENDING_NAME = "update-pending.json"


def update_log_path() -> Path:
    """``%LOCALAPPDATA%\\AMDownloader\\update.log`` — the swap helper's append-only log."""
    return appdata_dir(create=False) / LOG_NAME


def pending_update_path() -> Path:
    """Marker file recording an update whose result the next start must report."""
    return appdata_dir(create=False) / PENDING_NAME


def note_pending_update(version: str) -> None:
    """Record that an update to *version* was scheduled, best-effort.

    The next start consumes the marker: same-or-older version means the swap succeeded,
    a still-older running version means it failed. A blank (whitespace-only) version records
    nothing, so the next start can never announce an update to an empty version string.
    Never raises — a missing marker must not stop an otherwise working restart.
    """
    if not str(version).strip():
        return
    payload = json.dumps({"version": version, "from": __version__})
    try:
        path = pending_update_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8")
    except OSError:
        pass


def consume_pending_update() -> dict | None:
    """Read and clear the marker written by :func:`note_pending_update`, or return None."""
    path = pending_update_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    try:
        path.unlink()
    except OSError:
        pass
    return raw if isinstance(raw, dict) else None


def swap_script(portable: bool, downloaded: Path, target_exe: Path) -> str:
    """PowerShell that replaces the app after this process exits.

    Every line is transcripted to :func:`update_log_path` (append, timestamped) so a silent
    background update is never a black box. On failure the helper restores the previous
    build (the ``.old`` file it moved aside, or relies on install.ps1's own rollback for
    the installed layout), restarts it so the user is never left without an app, and exits
    non-zero; the next start reads the log's FAILED line through the pending marker.

    For the portable layout the order is deliberate: move the running exe to ``.old``, move
    the download into place, start it, and only delete ``.old`` once the new build has been
    seen still alive 1.5 s later. A PyInstaller onefile process stays running while it
    unpacks, so that check cannot race the extraction. An unstartable download (truncated,
    wrong architecture, missing DLL) therefore throws before the rollback copy is gone, and
    the catch restores a working exe. ``$launched`` stops the shared tail from starting the
    app a second time on that path.
    """
    if portable:
        action = (
            f"    Move-Item -LiteralPath $target -Destination $old -Force\n"
            "    Write-UpdateLog 'moved the current exe aside'\n"
            f"    Move-Item -LiteralPath '{downloaded}' -Destination $target -Force\n"
            "    Write-UpdateLog 'installed the new exe'\n"
            "    $new = Start-Process -FilePath $target -PassThru\n"
            "    Start-Sleep -Milliseconds 1500\n"
            "    if (-not (Get-Process -Id $new.Id -ErrorAction SilentlyContinue)) {\n"
            "        throw 'the new build exited immediately'\n"
            "    }\n"
            "    Write-UpdateLog 'the new build is running'\n"
            "    Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue\n"
            "    Write-UpdateLog 'removed the previous exe'\n"
            "    $launched = $true\n"
        )
    else:
        action = (
            "$tmp = Join-Path $env:TEMP ('amdl-update-' + [guid]::NewGuid().ToString('N'))\n"
            "    New-Item -ItemType Directory -Path $tmp -Force | Out-Null\n"
            f"    Expand-Archive -LiteralPath '{downloaded}' -DestinationPath $tmp -Force\n"
            "    Write-UpdateLog 'extracted, running the installer'\n"
            "    & (Join-Path $tmp 'install.ps1') -Source (Join-Path $tmp 'AMDownloader') "
            "*>&1 | ForEach-Object { Write-UpdateLog ('installer: ' + $_) }\n"
            "    if ($LASTEXITCODE -ne 0) { throw ('installer exited ' + $LASTEXITCODE) }\n"
            "    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue\n"
        )
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "$log = Join-Path $env:LOCALAPPDATA 'AMDownloader\\update.log'\n"
        "New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null\n"
        "function Write-UpdateLog([string]$message) {\n"
        "    ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message) |\n"
        "        Add-Content -LiteralPath $log -Encoding UTF8\n"
        "}\n"
        f"$target = '{target_exe}'\n"
        f"$old = '{target_exe}.old'\n"
        "$launched = $false\n"
        "try {\n"
        "    Write-UpdateLog 'update swap started'\n"
        f"    $parent = {os.getpid()}\n"
        "    for ($i = 0; $i -lt 120; $i++) {\n"
        "        if (-not (Get-Process -Id $parent -ErrorAction SilentlyContinue)) { break }\n"
        "        Start-Sleep -Milliseconds 500\n"
        "    }\n"
        "    Start-Sleep -Milliseconds 300\n"
        + action +
        "    Write-UpdateLog 'update swap complete, restarting the app'\n"
        "    if (-not $launched) { Start-Process -FilePath $target }\n"
        "} catch {\n"
        "    Write-UpdateLog ('FAILED ' + $_.Exception.Message)\n"
        "    if (Test-Path -LiteralPath $old) {\n"
        "        Move-Item -LiteralPath $old -Destination $target -Force "
        "-ErrorAction SilentlyContinue\n"
        "        Write-UpdateLog 'restored the previous build'\n"
        "    }\n"
        "    if (Test-Path -LiteralPath $target) {\n"
        "        Start-Process -FilePath $target\n"
        "        Write-UpdateLog 'restarted the previous version'\n"
        "    }\n"
        "    exit 1\n"
        "}\n"
    )


def _artifact_url(release: Release, portable: bool) -> str:
    url = release.portable_url if portable else release.setup_url
    if not url:
        raise UpdatePermanentError("the release does not contain the needed file")
    return url


def _download_target(portable: bool) -> Path:
    return Path(tempfile.gettempdir()) / (
        "AMDownloader-update.exe" if portable else "AMDownloader-update.zip")


def prepare(release: Release, *, proxy_setting: str = "",
            environ: Mapping[str, str] | None = None,
            proxy_password: str = "",
            progress: Callable[[int, int | None], None] | None = None,
            cancel: threading.Event | None = None,
            **download_kwargs: object) -> tuple[bool, Path, Path]:
    """Download the right artifact for this build and return what the swap needs.

    Nothing here touches the running exe: it is the slow network part, designed to run on a
    worker thread. ``launch_swap`` finishes the hand-off.
    """
    portable = is_portable()
    url = _artifact_url(release, portable)
    downloaded = _download_target(portable)
    if downloaded.exists():
        downloaded.unlink()
    download(url, downloaded, proxy_setting=proxy_setting, environ=environ,
             proxy_password=proxy_password, progress=progress, cancel=cancel,
             **download_kwargs)
    return portable, downloaded, Path(sys.executable)


def launch_swap(portable: bool, downloaded: Path, target_exe: Path) -> str:
    """Write the PowerShell swap helper, start it, and return its path.

    The caller must exit promptly afterwards; the helper waits for this PID and then swaps
    and relaunches. Fast, so it runs on the GUI thread after the download completes.
    """
    script = Path(tempfile.gettempdir()) / "amdl-apply-update.ps1"
    script.write_text(swap_script(portable, downloaded, target_exe), encoding="utf-8")
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
         "-File", os.fspath(script)],
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return os.fspath(script)


def apply(release: Release, *, proxy_setting: str = "",
          environ: Mapping[str, str] | None = None,
          proxy_password: str = "",
          progress: Callable[[int, int | None], None] | None = None,
          cancel: threading.Event | None = None) -> str:
    """Download the right artifact and schedule the swap.

    Returns the path of the helper script that was started. The caller should exit
    immediately afterwards. The GUI avoids this whole function by calling
    :func:`prepare` on a worker thread and :func:`launch_swap` on the main thread; this is
    the synchronous path for the CLI and any existing caller.
    """
    portable, downloaded, target = prepare(
        release, proxy_setting=proxy_setting, environ=environ,
        proxy_password=proxy_password, progress=progress, cancel=cancel)
    return launch_swap(portable, downloaded, target)


__all__ = [
    "PROXY_AUTO",
    "PROXY_DIRECT",
    "RELEASES_API",
    "Release",
    "UpdateCancelled",
    "UpdateConnectError",
    "UpdateDownloadError",
    "UpdatePermanentError",
    "UpdateSizeError",
    "UpdateTransferError",
    "apply",
    "check",
    "consume_pending_update",
    "download",
    "install_dir",
    "is_newer",
    "is_portable",
    "launch_swap",
    "note_pending_update",
    "parse_release",
    "parse_version",
    "pending_update_path",
    "prepare",
    "redact_proxy_url",
    "resolve_proxy",
    "routes_for",
    "swap_script",
    "update_log_path",
    "validate_proxy_setting",
]
