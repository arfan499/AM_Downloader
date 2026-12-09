"""Thin ``http.client`` wrapper: request building, TLS, redirects, proxy, Basic auth.

Design notes
------------
* One :class:`HttpConnection` maps to one TCP socket.  A worker owns one instance for its
  whole life, which is how successive ``Range`` requests reuse the connection (no new
  TCP/TLS handshake per segment).
* ALPN is never configured, so the server answers over HTTP/1.1 and every worker gets its
  own congestion window (the plan's R3 decision).
* ``Accept-Encoding: identity`` is always forced so byte offsets in a ``Range`` response
  match the file on disk.
"""

from __future__ import annotations

import base64
import http.client
import os
import socket
import ssl
import threading
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from types import TracebackType

from amdownloader.engine.errors import PermanentError, TransientError
from amdownloader.util.urlutil import UrlParts, resolve_redirect, split_url

USER_AGENT = "AMDownloader/0.1"
MAX_REDIRECTS = 10
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_TIMEOUT = 30.0
# Never forwarded when a redirect (or a worker request to a redirected target) crosses an
# origin boundary: the credentials belong to the origin the user typed, not the new host.
SENSITIVE_HEADERS = ("authorization", "cookie")


class _ClosingHTTPConnection(http.client.HTTPConnection):
    """Ensure a partially initialized socket is discarded when connect fails."""

    def __init__(self, *args: object, abort_event: threading.Event | None = None, **kwargs: object) -> None:
        self._abort_event = abort_event
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        try:
            super().connect()
            if self._abort_event is not None and self._abort_event.is_set():
                raise OSError("connection aborted")
        except BaseException:
            # HTTPConnection.connect assigns the socket before setup completes. A failure
            # in setsockopt/tunnelling can otherwise leave that socket attached to conn.
            sock, self.sock = self.sock, None
            if sock is not None:
                try:
                    sock.close()
                except BaseException:
                    # Cleanup must not replace the setup/connect exception.
                    pass
            raise


class _ClosingHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS counterpart; also covers TLS wrapping and CONNECT setup failures."""

    def __init__(self, *args: object, abort_event: threading.Event | None = None, **kwargs: object) -> None:
        self._abort_event = abort_event
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        try:
            super().connect()
            if self._abort_event is not None and self._abort_event.is_set():
                raise OSError("connection aborted")
        except BaseException:
            sock, self.sock = self.sock, None
            if sock is not None:
                try:
                    sock.close()
                except BaseException:
                    # Cleanup must not replace the setup/connect exception.
                    pass
            raise


def strip_sensitive_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return *headers* without ``Authorization`` or ``Cookie`` (case-insensitive)."""
    return {key: value for key, value in headers.items()
            if key.lower() not in SENSITIVE_HEADERS}


# --------------------------------------------------------------------------- request building


def basic_auth_header(username: str, password: str) -> str:
    """Return an ``Authorization: Basic ...`` header value (RFC 7617)."""
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def range_header(start: int, end: int) -> str:
    """Return the inclusive byte-range header value."""
    if start < 0 or end < start:
        raise ValueError(f"invalid range {start}-{end}")
    return f"bytes={start}-{end}"


def build_headers(user_headers: Mapping[str, str] | None = None,
                  auth: tuple[str, str] | None = None,
                  user_agent: str = USER_AGENT) -> dict[str, str]:
    """Combine caller headers with the engine defaults.

    ``Accept-Encoding: identity`` and ``User-Agent`` are always present; caller values win
    except that gzip/br transfer encoding is never allowed to leak in.
    """
    headers: dict[str, str] = {
        "User-Agent": user_agent,
        "Accept-Encoding": "identity",
        "Accept": "*/*",
    }
    if user_headers:
        for key, value in user_headers.items():
            headers[key] = value
    headers["Accept-Encoding"] = "identity"
    if auth is not None and not any(k.lower() == "authorization" for k in headers):
        headers["Authorization"] = basic_auth_header(*auth)
    return headers


# --------------------------------------------------------------------------- proxy


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    """An HTTP proxy endpoint (HTTPS destinations are tunnelled with CONNECT)."""

    host: str
    port: int
    auth_header: str | None = None

    def authorization(self) -> dict[str, str]:
        return {"Proxy-Authorization": self.auth_header} if self.auth_header else {}


def _get_env(environ: Mapping[str, str], name: str) -> str | None:
    for key in (name.lower(), name.upper()):
        value = environ.get(key)
        if value:
            return value
    return None


def _parse_proxy(value: str) -> ProxyConfig:
    if "://" not in value:
        value = "http://" + value
    parsed = urllib.parse.urlsplit(value)
    if not parsed.hostname:
        raise ValueError(f"proxy URL has no host: {value!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid proxy port in {value!r}") from exc
    auth_header = None
    if parsed.username is not None:
        password = parsed.password or ""
        auth_header = basic_auth_header(urllib.parse.unquote(parsed.username),
                                        urllib.parse.unquote(password))
    return ProxyConfig(parsed.hostname, port or 8080, auth_header)


def _bypass_proxy(url_parts: UrlParts, no_proxy: str | None) -> bool:
    if not no_proxy:
        return False
    host = url_parts.host.lower()
    port = url_parts.port
    for raw_entry in no_proxy.replace(";", ",").split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        entry_host, sep, entry_port = entry.partition(":")
        if sep and entry_port.isdigit() and int(entry_port) != port:
            continue
        entry_host = entry_host.lstrip(".")
        if host == entry_host or host.endswith("." + entry_host):
            return True
    return False


def proxy_from_env(url: str, environ: Mapping[str, str] | None = None) -> ProxyConfig | None:
    """Return the proxy configured by environment variables for *url*, if any.

    Honours ``http_proxy``/``https_proxy``/``all_proxy`` (any case) and ``no_proxy``
    (comma-separated host suffixes, optional ports, ``*``).
    """
    env = os.environ if environ is None else environ
    parts = split_url(url)
    if _bypass_proxy(parts, _get_env(env, "no_proxy")):
        return None
    raw = _get_env(env, f"{parts.scheme}_proxy") or _get_env(env, "all_proxy")
    return _parse_proxy(raw) if raw else None


# --------------------------------------------------------------------------- response


class Response:
    """A live HTTP response bound to its connection."""

    def __init__(self, raw: http.client.HTTPResponse, url: str) -> None:
        self._raw = raw
        self.url = url
        self.status: int = raw.status
        self.reason: str = raw.reason
        self.headers = raw.headers

    def header(self, name: str, default: str | None = None) -> str | None:
        value = self.headers.get(name)
        return default if value is None else value

    def read(self, amount: int = 65536) -> bytes:
        return self._raw.read(amount)

    @property
    def will_close(self) -> bool:
        return bool(self._raw.will_close)

    @property
    def length(self) -> int | None:
        value = self.headers.get("Content-Length")
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    def close(self) -> None:
        self._raw.close()

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()


# --------------------------------------------------------------------------- connection


class HttpConnection:
    """A keep-alive HTTP/1.1 connection that follows redirects.

    Not internally locked: one worker owns one instance.  ``request`` may switch the
    underlying socket when a redirect changes scheme/host/port.
    """

    def __init__(self, timeout: float = DEFAULT_TIMEOUT,
                 ssl_context: ssl.SSLContext | None = None,
                 environ: Mapping[str, str] | None = None,
                 user_agent: str = USER_AGENT) -> None:
        self.timeout = timeout
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._environ = environ
        self._user_agent = user_agent
        self._conn: http.client.HTTPConnection | None = None
        self._origin: tuple[str, str, int] | None = None
        self._proxy: ProxyConfig | None = None
        self._abort_event = threading.Event()

    # -- public ------------------------------------------------------------

    def request(self, method: str, url: str, headers: Mapping[str, str] | None = None,
                auth: tuple[str, str] | None = None, follow_redirects: bool = True) -> Response:
        """Send a request and return the final :class:`Response`.

        Redirects are followed up to :data:`MAX_REDIRECTS`; the response carries the final
        URL in ``Response.url``.
        """
        merged_base = dict(headers or {})
        if self._abort_event.is_set():
            raise TransientError(f"{method} {url} failed: connection aborted")
        current = url
        previous_origin: tuple[str, str, int] | None = None
        drop_sensitive = False
        for hop in range(MAX_REDIRECTS + 1):
            parts = split_url(current)
            if previous_origin is not None and parts.origin != previous_origin:
                # Never leak credentials across a scheme/host/port change.
                drop_sensitive = True
            hop_headers = build_headers(
                merged_base, None if drop_sensitive else auth, self._user_agent)
            if drop_sensitive:
                hop_headers = strip_sensitive_headers(hop_headers)
            conn, target = self._connection_for(parts, current)
            try:
                conn.request(method, target, headers=hop_headers)
                # abort() may have run while connect/request was still establishing the
                # socket. In that case it could not shut down the not-yet-published socket.
                if self._abort_event.is_set():
                    raise OSError("connection aborted")
                raw = conn.getresponse()
            except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
                self.close()
                raise TransientError(f"{method} {current} failed: {exc}") from exc
            response = Response(raw, current)
            if follow_redirects and response.status in REDIRECT_STATUSES:
                location = response.header("Location")
                if not location:
                    response.close()
                    raise PermanentError(f"HTTP {response.status} without Location from {current}")
                response.close()
                if hop >= MAX_REDIRECTS:
                    raise PermanentError(f"too many redirects (> {MAX_REDIRECTS}) from {url}")
                previous_origin = parts.origin
                try:
                    current = resolve_redirect(current, location)
                except ValueError as exc:
                    raise PermanentError(f"bad redirect from {current}: {exc}") from exc
                continue
            return response
        raise PermanentError(f"too many redirects (> {MAX_REDIRECTS}) from {url}")  # pragma: no cover

    def abort(self) -> None:
        """Permanently invalidate this instance and hard-stop its current socket.

        Shutdown is attempted without taking ownership away from the request thread; that
        thread remains responsible for closing the response and connection.
        """
        # Detach ownership before shutting down. HTTPConnection.close() also closes its
        # stored HTTPResponse; doing that here races an active HTTPResponse.read().
        self._abort_event.set()
        conn = self._conn
        sock = getattr(conn, "sock", None) if conn is not None else None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        # Keep the connection attached; its owner closes it after read unwinds. A shutdown
        # failure is not proof of cancellation; callers must retain worker references.

    def close(self) -> None:
        """Close the underlying socket (idempotent)."""
        conn, self._conn = self._conn, None
        self._origin = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def __enter__(self) -> "HttpConnection":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()

    # -- internals ---------------------------------------------------------

    def _connection_for(self, parts: UrlParts,
                        url: str) -> tuple[http.client.HTTPConnection, str]:
        proxy = proxy_from_env(url, self._environ)
        if self._conn is not None and self._origin == parts.origin and self._proxy == proxy:
            return self._conn, self._request_target(parts, proxy)
        self.close()
        self._proxy = proxy
        self._conn = self._open(parts, proxy)
        self._origin = parts.origin
        return self._conn, self._request_target(parts, proxy)

    def _open(self, parts: UrlParts, proxy: ProxyConfig | None) -> http.client.HTTPConnection:
        if proxy is not None:
            if parts.scheme == "https":
                conn = _ClosingHTTPSConnection(
                    proxy.host, proxy.port, timeout=self.timeout, context=self._ssl_context,
                    abort_event=self._abort_event)
                conn.set_tunnel(parts.host, parts.port, headers=proxy.authorization())
                return conn
            return _ClosingHTTPConnection(proxy.host, proxy.port, timeout=self.timeout,
                                          abort_event=self._abort_event)
        if parts.scheme == "https":
            return _ClosingHTTPSConnection(
                parts.host, parts.port, timeout=self.timeout, context=self._ssl_context,
                abort_event=self._abort_event)
        return _ClosingHTTPConnection(parts.host, parts.port, timeout=self.timeout,
                                      abort_event=self._abort_event)

    @staticmethod
    def _request_target(parts: UrlParts, proxy: ProxyConfig | None) -> str:
        if proxy is not None and parts.scheme == "http":
            return parts.absolute()
        return parts.request_target


__all__ = [
    "DEFAULT_TIMEOUT",
    "HttpConnection",
    "MAX_REDIRECTS",
    "ProxyConfig",
    "REDIRECT_STATUSES",
    "SENSITIVE_HEADERS",
    "Response",
    "basic_auth_header",
    "build_headers",
    "proxy_from_env",
    "range_header",
    "strip_sensitive_headers",
]
