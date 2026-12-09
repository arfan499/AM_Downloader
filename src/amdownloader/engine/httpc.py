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
from dataclasses import dataclass, replace
from types import TracebackType

from amdownloader.engine.errors import PermanentError, TransientError
from amdownloader.util.proxy import DIRECT, ProxyEndpoint, parse_spec, tunneled_connection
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


def _endpoint_from_env(url: str, parts: UrlParts,
                       environ: Mapping[str, str] | None) -> ProxyEndpoint | None:
    """Resolve the proxy an environment variable selects for *url*, as a :class:`ProxyEndpoint`.

    Mirrors :func:`proxy_from_env`'s ``no_proxy`` / scheme / ``all_proxy`` precedence but returns
    the unified endpoint type the engine routes on.  A syntactically broken env value yields
    ``None`` (a direct connection) rather than raising, so a stray ``socks5://`` in the
    environment can never take down a download.
    """
    env = os.environ if environ is None else environ
    if _bypass_proxy(parts, _get_env(env, "no_proxy")):
        return None
    raw = _get_env(env, f"{parts.scheme}_proxy") or _get_env(env, "all_proxy")
    if not raw:
        return None
    try:
        resolved = parse_spec(raw)
    except ValueError:
        return None
    if resolved is None or resolved is DIRECT:
        return None
    return resolved


def _forward_http_proxy(endpoint: ProxyEndpoint | None, parts: UrlParts) -> bool:
    """True when a plain-HTTP request is forwarded to an HTTP proxy (needs absolute-URI target)."""
    return endpoint is not None and endpoint.kind == "http" and parts.scheme == "http"


def _redact_password(text: str, password: str, raw_spec: str) -> str:
    """Return *text* with any known proxy password replaced by ``***``.

    Used only to build a safe diagnostic string.  ``parse_spec``'s own error messages never
    include the userinfo, but the separately supplied password and any password embedded in the
    raw spec are scrubbed defensively so this string can never leak a secret into a log or UI.
    """
    result = text
    if password:
        result = result.replace(password, "***")
    try:
        split = urllib.parse.urlsplit(raw_spec if "://" in raw_spec else "http://" + raw_spec)
        embedded = urllib.parse.unquote(split.password) if split.password else ""
    except ValueError:
        embedded = ""
    if embedded:
        result = result.replace(embedded, "***")
    return result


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
                 user_agent: str = USER_AGENT,
                 proxy: str = "",
                 proxy_password: str = "") -> None:
        self.timeout = timeout
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._environ = environ
        self._user_agent = user_agent
        self._conn: http.client.HTTPConnection | None = None
        self._origin: tuple[str, str, int] | None = None
        # The resolved endpoint backing the live socket, or None for a direct connection.  This
        # (not the raw string) drives the keep-alive reuse test so two different proxies, or a
        # proxy versus direct, never share a socket.
        self._endpoint: ProxyEndpoint | None = None
        self._abort_event = threading.Event()
        # A bad proxy field must not crash a download, and a windowed PyInstaller build has
        # ``sys.stdout is None`` so we must never print.  Instead the reason is stashed here for
        # the caller to surface in the UI, with any password scrubbed out.
        self.proxy_error: str | None = None
        self._proxy_password = proxy_password or ""
        self._explicit = self._resolve_explicit(proxy)

    # -- proxy resolution --------------------------------------------------

    def _resolve_explicit(self, proxy: str):  # -> ProxyEndpoint | DIRECT | None
        """Turn the constructor's ``proxy`` string into an endpoint, ``DIRECT`` or ``None``.

        ``""`` -> ``None`` (resolve automatically from the environment); ``"direct"`` -> the
        sentinel (never proxy); anything else -> :func:`parse_spec`.  A parse error falls back to
        automatic and records the reason in ``self.proxy_error`` without leaking the password.

        Password precedence (final decision): when a proxy is given, the ``proxy_password``
        constructor argument WINS over any password carried in the ``proxy`` spec itself.  The UI
        stores the secret in its own field, so the stored spec never contains a password; an inline
        ``user:pass@host`` password only appears in a hand-edited config.  A non-empty
        ``proxy_password`` therefore always replaces it; the spec's own password is used only when
        ``proxy_password`` is empty.
        """
        try:
            resolved = parse_spec(proxy)
        except ValueError as exc:
            self.proxy_error = _redact_password(f"invalid proxy setting: {exc}",
                                                self._proxy_password, proxy)
            return None
        if isinstance(resolved, ProxyEndpoint):
            # parse_spec may return a password embedded in the spec; the separately supplied
            # password wins, otherwise the spec's own is kept.
            return replace(resolved,
                           password=self._proxy_password or (resolved.password or None))
        return resolved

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
            endpoint = self._resolve_endpoint(current, parts)
            if _forward_http_proxy(endpoint, parts) and endpoint is not None:
                # A plain-HTTP request forwarded to an HTTP proxy carries the proxy credentials as
                # an ordinary request header (CONNECT tunnels carry them via set_tunnel instead).
                proxy_auth = endpoint.auth_header
                if proxy_auth is not None:
                    hop_headers["Proxy-Authorization"] = proxy_auth
            conn, target = self._connection_for(parts, current, endpoint)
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
        self._endpoint = None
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

    def _resolve_endpoint(self, url: str, parts: UrlParts) -> ProxyEndpoint | None:
        """Pick the proxy endpoint for *parts*, honouring the explicit ``proxy`` setting.

        * an explicit ``"direct"`` (the sentinel) -> ``None`` (never proxy, even with env vars);
        * an explicit endpoint -> that endpoint (the same proxy for every destination);
        * otherwise (``""`` or a field that failed to parse) -> resolve from the environment.
        """
        explicit = self._explicit
        if explicit is DIRECT:
            return None
        if isinstance(explicit, ProxyEndpoint):
            return explicit
        return _endpoint_from_env(url, parts, self._environ)

    def _connection_for(self, parts: UrlParts, url: str,
                        endpoint: ProxyEndpoint | None) -> tuple[http.client.HTTPConnection, str]:
        if (self._conn is not None and self._origin == parts.origin
                and self._endpoint == endpoint):
            return self._conn, self._request_target(parts, endpoint)
        self.close()
        self._endpoint = endpoint
        self._conn = self._open(parts, endpoint)
        self._origin = parts.origin
        return self._conn, self._request_target(parts, endpoint)

    def _open(self, parts: UrlParts,
              endpoint: ProxyEndpoint | None) -> http.client.HTTPConnection:
        """Build the underlying connection for *parts*, routed through *endpoint* if any.

        Routing table (``endpoint is None`` means a direct connection to the origin):

        * kind ``http``  + http origin -> forward proxy: plain socket to the proxy, absolute-URI
          request target, ``Proxy-Authorization`` added as a request header (see ``request``).
        * kind ``http``  + https origin -> CONNECT tunnel: ``_ClosingHTTPSConnection`` to the
          proxy with ``set_tunnel``; origin-form target, proxy auth carried in the tunnel headers.
        * kind ``https`` / socks*       -> ``proxy.tunneled_connection``: TLS-to-proxy then CONNECT
          (https), or the SOCKS handshake; origin-form target in both cases.  A TLS proxy needs the
          CONNECT itself encrypted to the proxy, which the ``set_tunnel`` mechanics (which send a
          plaintext CONNECT) cannot provide, so these kinds go through the tunnel helper.
        * ``None``                      -> direct connection to the origin.
        """
        if endpoint is None:
            if parts.scheme == "https":
                return _ClosingHTTPSConnection(
                    parts.host, parts.port, timeout=self.timeout, context=self._ssl_context,
                    abort_event=self._abort_event)
            return _ClosingHTTPConnection(parts.host, parts.port, timeout=self.timeout,
                                          abort_event=self._abort_event)
        if endpoint.kind == "http":
            if parts.scheme == "https":
                conn = _ClosingHTTPSConnection(
                    endpoint.host, endpoint.port, timeout=self.timeout, context=self._ssl_context,
                    abort_event=self._abort_event)
                auth = endpoint.auth_header
                headers = {"Proxy-Authorization": auth} if auth is not None else None
                conn.set_tunnel(parts.host, parts.port, headers=headers)
                return conn
            return _ClosingHTTPConnection(endpoint.host, endpoint.port, timeout=self.timeout,
                                          abort_event=self._abort_event)
        # https / socks4 / socks4a / socks5 all tunnel through util.proxy.
        return tunneled_connection(parts, endpoint, timeout=self.timeout,
                                   ssl_context=self._ssl_context)

    @staticmethod
    def _request_target(parts: UrlParts, endpoint: ProxyEndpoint | None) -> str:
        # Only a plain-HTTP request forwarded to an HTTP proxy uses the absolute URI; every other
        # route (direct, a CONNECT tunnel, or any SOCKS tunnel) speaks origin-form to the target.
        if _forward_http_proxy(endpoint, parts):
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
