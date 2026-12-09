"""Standard-library proxy transport: HTTP, HTTPS(CONNECT), SOCKS4, SOCKS4a, SOCKS5.

This module is a leaf: it depends only on the Python standard library and on nothing in
``amdownloader.engine`` or ``amdownloader.app``.  It exists so the download engine and the
self-updater can route through the same proxy logic once the transport work is integrated
(that integration is a separate task; this module is delivered standalone).

Public surface
--------------
* :class:`ProxyKind`-valued endpoints: :class:`ProxyEndpoint` (frozen dataclass).
* :func:`parse_spec` / :func:`normalise_spec` for reading and storing the user's proxy field.
* The :data:`DIRECT` sentinel so "explicitly no proxy" is distinguishable from "resolve it".
* :func:`connect_socket` (to the proxy) and :func:`open_tunnel` (to the destination).
* :func:`opener_for` producing a ``urllib`` opener for the updater.
* :class:`ProxyError` - one exception type for every proxy failure.

Protocol references
-------------------
* HTTP ``CONNECT`` tunnelling: RFC 9110 section 9.3.6 (and the ``Proxy-Authorization`` /
  Basic scheme of RFC 7617).
* SOCKS5: RFC 1928 (greeting, request/reply, address types, REP codes).
* SOCKS5 username/password sub-negotiation: RFC 1929.
* SOCKS4 / SOCKS4a: the SOCKS4 protocol specification (NEC, 1997) - the ``0.0.0.1`` sentinel
  plus trailing hostname distinguishes SOCKS4a from plain SOCKS4.

Nothing in this module performs network I/O at import time, and nothing ever prints.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import socket
import ssl
import struct
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, Union

__all__ = [
    "DIRECT",
    "DEFAULT_PORTS",
    "PROXY_KINDS",
    "ProxyEndpoint",
    "ProxyError",
    "ProxyKind",
    "connect_socket",
    "normalise_spec",
    "open_tunnel",
    "opener_for",
    "parse_spec",
    "tunneled_connection",
]

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the runtime leaf-free
    from amdownloader.util.urlutil import UrlParts

# --------------------------------------------------------------------------- kinds and sentinels

ProxyKind = Literal["http", "https", "socks4", "socks4a", "socks5"]

PROXY_KINDS: Final[frozenset[str]] = frozenset(
    {"http", "https", "socks4", "socks4a", "socks5"}
)

#: Default port per kind when the user omits one.
DEFAULT_PORTS: Final[dict[str, int]] = {
    "http": 8080,
    "https": 8080,
    "socks4": 1080,
    "socks4a": 1080,
    "socks5": 1080,
}

# ``socks5h`` is the common alias meaning "SOCKS5 with remote DNS", which is exactly what our
# SOCKS5 request does for a domain name (ATYP 3). It is normalised to plain socks5.
_SCHEME_ALIASES: Final[dict[str, ProxyKind]] = {
    "http": "http",
    "https": "https",
    "socks4": "socks4",
    "socks4a": "socks4a",
    "socks5": "socks5",
    "socks5h": "socks5",
}

_AUTO_WORDS: Final[frozenset[str]] = frozenset({"", "auto", "system"})
_DIRECT_WORDS: Final[frozenset[str]] = frozenset({"direct", "none", "off"})

# The longest handshake response we will buffer. ``CONNECT`` reply headers must fit; anything
# larger is treated as a broken/hostile proxy rather than read forever.
_MAX_HEAD_BYTES: Final[int] = 64 * 1024


class _Direct:
    """Sentinel type for :data:`DIRECT` so ``isinstance``/``is`` can identify it.

    ``None`` already means "resolve automatically"; this object means the user explicitly
    chose no proxy. Keeping them distinct stops an accidental environment proxy from overriding
    a deliberate "direct" setting.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid only
        return "DIRECT"


#: Returned by :func:`parse_spec` for ``direct`` / ``none`` / ``off``.
DIRECT: Final[_Direct] = _Direct()


# --------------------------------------------------------------------------- errors

# SOCKS5 REP codes (RFC 1928 section 6). Keyed by the numeric reply byte.
_SOCKS5_REP: Final[dict[int, str]] = {
    0x01: "general SOCKS server failure",
    0x02: "connection not allowed by ruleset",
    0x03: "network unreachable",
    0x04: "host unreachable",
    0x05: "connection refused",
    0x06: "TTL expired",
    0x07: "command not supported",
    0x08: "address type not supported",
}

# SOCKS4 CD codes (server reply byte 2). 0x5A = request granted.
_SOCKS4_CD: Final[dict[int, str]] = {
    0x5B: "request rejected or failed",
    0x5C: "request rejected because SOCKS server cannot connect to identd",
    0x5D: "request rejected because the client program and identd report different user-ids",
}


class ProxyError(OSError):
    """A single exception type for every proxy failure.

    ``phase`` records where the handshake failed (``"connect"``, ``"handshake"``,
    ``"connect-command"`` or ``"auth"``) so callers can distinguish a dead proxy from a
    rejected credential. ``kind`` names the proxy kind when known. The formatted message is
    always safe to show a user and never contains the password.
    """

    def __init__(self, message: str, *, kind: str | None = None,
                 phase: str = "handshake") -> None:
        super().__init__(message)
        self.kind = kind
        self.phase = phase


# --------------------------------------------------------------------------- endpoint

@dataclass(frozen=True, slots=True)
class ProxyEndpoint:
    """A parsed proxy endpoint.

    ``kind`` is a member of :data:`PROXY_KINDS`. ``username`` / ``password`` are the decoded
    credentials (``None`` when the spec carried no userinfo). The dataclass is frozen and uses
    ``__slots__`` so an endpoint is cheap and safe to share across threads.
    """

    kind: ProxyKind
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def display(self) -> str:
        """A logging- and UI-safe ``kind://host:port`` string with NO userinfo."""
        return f"{self.kind}://{self.host}:{self.port}"

    @property
    def auth_header(self) -> str | None:
        """``Proxy-Authorization`` value for http/https kinds, else ``None``.

        Basic credentials only make sense for an HTTP proxy (RFC 7617); the SOCKS kinds carry
        their credentials inside the handshake instead, so they deliberately return ``None``.
        """
        if self.kind not in ("http", "https") or self.username is None:
            return None
        raw = f"{self.username}:{self.password or ''}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    @property
    def redacted_url(self) -> str:
        """Full URL with the password replaced by ``***`` - diagnostics only, never secrets."""
        if self.username is None:
            return self.display
        userinfo = self.username
        if self.password is not None:
            userinfo = f"{self.username}:***"
        return f"{self.kind}://{userinfo}@{self.host}:{self.port}"


# ``parse_spec`` returns one of: a concrete endpoint, the DIRECT sentinel, or None (auto).
ProxyResolution = Union[ProxyEndpoint, _Direct, None]


# --------------------------------------------------------------------------- parsing

def _is_ipv4_literal(host: str) -> bool:
    """True when *host* is a dotted IPv4 address (not a hostname)."""
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv4Address)
    except ValueError:
        return False


def _is_ipv6_literal(host: str) -> bool:
    """True when *host* is an IPv6 address literal."""
    try:
        return isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        return False


def parse_spec(raw: str) -> ProxyResolution:
    """Parse a user-supplied proxy field into a :class:`ProxyEndpoint`.

    Returns ``None`` for the automatic words (``""``, ``"auto"``, ``"system"``) and the
    :data:`DIRECT` sentinel for ``"direct"``/``"none"``/``"off"``. Raises :class:`ValueError`
    with a short, human-readable message for anything unusable (missing host, bad port,
    unknown scheme, whitespace in the host).
    """
    text = (raw or "").strip()
    lowered = text.lower()
    if lowered in _AUTO_WORDS:
        return None
    if lowered in _DIRECT_WORDS:
        return DIRECT

    scheme: ProxyKind
    rest = text
    if "://" in text:
        scheme_part, _, rest = text.partition("://")
        scheme_key = scheme_part.lower()
        if scheme_key not in _SCHEME_ALIASES:
            raise ValueError(f"unknown proxy scheme {scheme_part!r}")
        scheme = _SCHEME_ALIASES[scheme_key]
    else:
        # A bare "host:port" (optionally with userinfo) means an HTTP proxy.
        scheme = "http"

    # Split off userinfo at the LAST '@' so a URL-encoded '@' inside the credentials does not
    # cut the host away. The host itself must not contain '@'.
    if "@" in rest:
        userinfo, _, hostport = rest.rpartition("@")
        if ":" in userinfo:
            user_part, _, pass_part = userinfo.partition(":")
            username: str | None = urllib.parse.unquote(user_part)
            password: str | None = urllib.parse.unquote(pass_part)
        else:
            # A bare "u@host" means username with an empty password.
            username = urllib.parse.unquote(userinfo)
            password = ""
    else:
        username = None
        password = None
        hostport = rest

    host, port = _split_hostport(hostport, DEFAULT_PORTS[scheme])
    if not host:
        raise ValueError("proxy spec has no host")
    if any(ch.isspace() for ch in host):
        raise ValueError("proxy host contains whitespace")

    return ProxyEndpoint(kind=scheme, host=host, port=port, username=username, password=password)


def _split_hostport(hostport: str, default_port: int) -> tuple[str, int]:
    """Return ``(host, port)`` from the authority, honouring ``[ipv6]`` bracket form."""
    host = hostport
    port: int | None = None
    if hostport.startswith("["):
        # Bracketed IPv6 literal: [::1]:1080
        close = hostport.find("]")
        if close == -1:
            raise ValueError("unbalanced [ in proxy host")
        host = hostport[1:close]
        remainder = hostport[close + 1:]
        if remainder.startswith(":"):
            port = _parse_port(remainder[1:])
        elif remainder:
            raise ValueError("unexpected text after proxy host")
        return _normalise_host(host), (port if port is not None else default_port)
    if ":" in hostport:
        host_part, _, port_part = hostport.rpartition(":")
        host = host_part
        port = _parse_port(port_part)
    return _normalise_host(host), (port if port is not None else default_port)


def _normalise_host(host: str) -> str:
    # Hostnames are case-insensitive; IPv6 literals keep their own canonical form via the
    # ipaddress module inside connect helpers, so lower-casing here is always safe.
    return host.lower()


def _parse_port(port_text: str) -> int:
    if not port_text.isdigit():
        raise ValueError(f"proxy port is not a number: {port_text!r}")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError(f"proxy port out of range: {port}")
    return port


def normalise_spec(raw: str) -> str:
    """Canonical storage form for a proxy field.

    ``""`` for automatic, ``"direct"`` for the sentinel, otherwise the endpoint URL WITHOUT the
    password but WITH any username (percent-encoded), with the port always written explicitly,
    e.g. ``"socks5://user@host:1080"``. The password is handled by the settings layer, not here.
    """
    endpoint = parse_spec(raw)
    if endpoint is None:
        return ""
    if endpoint is DIRECT:
        return "direct"
    userinfo = ""
    if endpoint.username is not None:
        userinfo = urllib.parse.quote(endpoint.username, safe="") + "@"
    return f"{endpoint.kind}://{userinfo}{endpoint.host}:{endpoint.port}"


# --------------------------------------------------------------------------- low-level helpers

def _set_timeout(sock: socket.socket, timeout: float) -> None:
    """Apply *timeout* defensively (some test fakes hand back an object without settimeout)."""
    setter = getattr(sock, "settimeout", None)
    if callable(setter):
        setter(timeout)


def _recv_exact(sock: socket.socket, count: int, *, kind: str | None,
                phase: str = "handshake") -> bytes:
    """Read exactly *count* bytes or raise.

    Every handshake field is fixed-length, so a bare ``recv(4096)`` would either block waiting
    for bytes the protocol never sends or over-read into the tunnelled stream. This reads in a
    loop until *count* bytes are collected; ``0x00`` short read means the peer closed early.
    """
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        try:
            part = sock.recv(remaining)
        except (socket.timeout, TimeoutError) as exc:
            raise ProxyError("proxy handshake timed out", kind=kind, phase="connect") from exc
        except OSError as exc:
            raise ProxyError(f"proxy socket error: {exc}", kind=kind, phase=phase) from exc
        if not part:
            raise ProxyError("proxy closed the connection during the handshake",
                             kind=kind, phase=phase)
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def connect_socket(endpoint: ProxyEndpoint, timeout: float) -> socket.socket:
    """Open a socket to the proxy itself (TCP, or TLS over TCP for kind ``"https"``).

    The returned socket already has *timeout* applied, so the subsequent handshake honours it.
    On any failure the socket is closed before :class:`ProxyError` is raised.
    """
    _require_endpoint(endpoint)
    sock: socket.socket | None = None
    try:
        infos = socket.getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProxyError(f"cannot resolve proxy host {endpoint.host!r}: {exc}",
                         kind=endpoint.kind, phase="connect") from exc
    last_error: Exception | None = None
    for family, socktype, proto, _canon, address in infos:
        try:
            sock = socket.socket(family, socktype, proto)
        except OSError as exc:
            last_error = exc
            continue
        _set_timeout(sock, timeout)
        try:
            sock.connect(address)
        except OSError as exc:
            last_error = exc
            try:
                sock.close()
            finally:
                sock = None
            continue
        if endpoint.kind == "https":
            # TLS to the proxy itself. Verification is left on: a proxy presenting an untrusted
            # certificate should fail loudly, exactly like an HTTPS origin would.
            try:
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=endpoint.host)
            except (ssl.SSLError, OSError) as exc:
                last_error = exc
                try:
                    sock.close()
                finally:
                    sock = None
                continue
        return sock
    message = f"cannot connect to proxy {endpoint.display}: {last_error}"
    raise ProxyError(message, kind=endpoint.kind, phase="connect")


def _require_endpoint(endpoint: object) -> None:
    if not isinstance(endpoint, ProxyEndpoint):
        raise ValueError(
            "expected a ProxyEndpoint; DIRECT and None do not have a transport route")


# --------------------------------------------------------------------------- tunnel

def open_tunnel(endpoint: ProxyEndpoint, host: str, port: int, timeout: float) -> socket.socket:
    """Return a connected socket ready to speak to ``host``:``port`` through *endpoint*.

    The returned socket is a live tunnel: whatever the caller writes goes to the destination and
    whatever it reads came from the destination. No handshake bytes are consumed past the point
    each protocol defines, so the start of the tunnelled stream is never lost.
    """
    _require_endpoint(endpoint)
    if not host:
        raise ValueError("open_tunnel requires a destination host")
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid destination port {port}")
    sock = connect_socket(endpoint, timeout)
    try:
        if endpoint.kind in ("http", "https"):
            _http_connect(sock, endpoint, host, port)
        elif endpoint.kind in ("socks4", "socks4a"):
            _socks4_connect(sock, endpoint, host, port)
        else:  # socks5
            _socks5_connect(sock, endpoint, host, port)
    except ProxyError:
        _safe_close(sock)
        raise
    except OSError as exc:
        _safe_close(sock)
        raise ProxyError(f"proxy handshake failed: {exc}", kind=endpoint.kind,
                         phase="handshake") from exc
    return sock


def _safe_close(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


def _http_connect(sock: socket.socket, endpoint: ProxyEndpoint, host: str, port: int) -> None:
    """Issue ``CONNECT host:port HTTP/1.1`` and validate a 2xx reply (RFC 9110 9.3.6).

    The response head is read **one byte at a time** until the terminating ``\\r\\n\\r\\n``. This
    is deliberate: ``recv(4096)`` would happily slurp the first bytes of the tunnelled stream
    (the server's real first packet) and we would have no place to put them back. Byte-by-byte
    reads stop exactly at the head boundary, so ``sock`` is returned pristine for the caller.
    """
    authority = f"{host}:{port}"
    request = (
        f"CONNECT {authority} HTTP/1.1\r\n"
        f"Host: {authority}\r\n"
    )
    auth = endpoint.auth_header
    if auth is not None:
        request += f"Proxy-Authorization: {auth}\r\n"
    request += "\r\n"
    sock.sendall(request.encode("ascii"))

    head = bytearray()
    while not head.endswith(b"\r\n\r\n"):
        try:
            byte = sock.recv(1)
        except (socket.timeout, TimeoutError) as exc:
            raise ProxyError("proxy CONNECT timed out", kind=endpoint.kind,
                             phase="connect-command") from exc
        if not byte:
            raise ProxyError("proxy closed the connection before completing CONNECT",
                             kind=endpoint.kind, phase="connect-command")
        head += byte
        if len(head) > _MAX_HEAD_BYTES:
            raise ProxyError("proxy CONNECT response is too large", kind=endpoint.kind,
                             phase="connect-command")
    _check_connect_status(bytes(head), endpoint.kind)


def _check_connect_status(head: bytes, kind: str) -> None:
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = status_line.split(" ", 2)
    if len(parts) < 2:
        raise ProxyError(f"proxy returned a malformed CONNECT response: {status_line!r}",
                         kind=kind, phase="connect-command")
    version = parts[0]
    code_text = parts[1]  # the numeric status is the SECOND field, the reason phrase is the third
    if not version.upper().startswith("HTTP/"):
        raise ProxyError(f"proxy CONNECT response is not HTTP: {status_line!r}",
                         kind=kind, phase="connect-command")
    try:
        status = int(code_text)
    except ValueError as exc:
        raise ProxyError(f"proxy CONNECT status is not numeric: {code_text!r}",
                         kind=kind, phase="connect-command") from exc
    if not 200 <= status < 300:
        reason = parts[2] if len(parts) > 2 else ""
        detail = f" {reason}" if reason else ""
        raise ProxyError(f"proxy CONNECT failed with HTTP {status}{detail}",
                         kind=kind, phase="connect-command")


def _socks4_connect(sock: socket.socket, endpoint: ProxyEndpoint, host: str, port: int) -> None:
    """SOCKS4 / SOCKS4a connect command (SOCKS4 protocol, NEC 1997).

    Plain SOCKS4 requires a dotted-IPv4 destination. When the host is not an IPv4 literal we
    fall back to SOCKS4a: set the destination IP to the ``0.0.0.1`` sentinel and append the
    hostname after the null-terminated user-id. SOCKS4 has no password field; the username only
    is used.
    """
    userid = (endpoint.username or "").encode("utf-8")
    port_bytes = struct.pack("!H", port)
    if _is_ipv4_literal(host):
        packet = (bytes((4, 1)) + port_bytes + socket.inet_aton(host) + userid + b"\x00")
    else:
        # SOCKS4a: DNULLIP (0.0.0.1) + userid\0 + hostname\0
        packet = (bytes((4, 1)) + port_bytes + b"\x00\x00\x00\x01"
                  + userid + b"\x00" + host.encode("utf-8") + b"\x00")
    sock.sendall(packet)

    reply = _recv_exact(sock, 8, kind=endpoint.kind, phase="connect-command")
    _vn, code, _rport_hi, _rport_lo = reply[0], reply[1], reply[2], reply[3]
    if code == 0x5A:
        return
    detail = _SOCKS4_CD.get(code, f"unknown reply code 0x{code:02x}")
    raise ProxyError(f"SOCKS4 request for {host}:{port} rejected: {detail}",
                     kind=endpoint.kind, phase="connect-command")


def _socks5_connect(sock: socket.socket, endpoint: ProxyEndpoint, host: str, port: int) -> None:
    """SOCKS5 greeting, optional RFC 1929 auth, then the CONNECT request (RFC 1928)."""
    _socks5_greeting(sock, endpoint)
    _socks5_request(sock, endpoint, host, port)


def _socks5_greeting(sock: socket.socket, endpoint: ProxyEndpoint) -> None:
    # Methods we can offer: always 0 (no auth); 2 (user/pass) only when a username is present.
    methods = bytearray([0x00])
    if endpoint.username is not None:
        methods.append(0x02)
    sock.sendall(bytes([0x05, len(methods)]) + bytes(methods))

    reply = _recv_exact(sock, 2, kind=endpoint.kind, phase="handshake")
    version, chosen = reply[0], reply[1]
    if version != 0x05:
        raise ProxyError(f"proxy sent an invalid SOCKS5 greeting version {version}",
                         kind=endpoint.kind, phase="handshake")
    if chosen == 0xFF:
        raise ProxyError("proxy accepted none of the offered SOCKS5 auth methods",
                         kind=endpoint.kind, phase="auth")
    if chosen == 0x00:
        return
    if chosen == 0x02:
        _socks5_password_auth(sock, endpoint)
        return
    # The server must pick a method we offered; anything else is a protocol violation.
    raise ProxyError(f"proxy selected an unsupported SOCKS5 method {chosen}",
                     kind=endpoint.kind, phase="auth")


def _socks5_password_auth(sock: socket.socket, endpoint: ProxyEndpoint) -> None:
    """RFC 1929 username/password sub-negotiation. The password is never echoed in errors."""
    user = (endpoint.username or "").encode("utf-8")
    pw = (endpoint.password or "").encode("utf-8")
    if len(user) > 255:
        raise ProxyError("SOCKS5 username is too long", kind=endpoint.kind, phase="auth")
    if len(pw) > 255:
        raise ProxyError("SOCKS5 password is too long", kind=endpoint.kind, phase="auth")
    packet = bytes([0x01, len(user)]) + user + bytes([len(pw)]) + pw
    sock.sendall(packet)
    reply = _recv_exact(sock, 2, kind=endpoint.kind, phase="auth")
    version, status = reply[0], reply[1]
    if version != 0x01:
        raise ProxyError(f"proxy sent an invalid SOCKS5 auth reply version {version}",
                         kind=endpoint.kind, phase="auth")
    if status != 0x00:
        # 0x01 = generic failure; 0x02 = username/password incorrect. Never include the secret.
        raise ProxyError("SOCKS5 proxy authentication was rejected",
                         kind=endpoint.kind, phase="auth")


def _socks5_request(sock: socket.socket, endpoint: ProxyEndpoint, host: str, port: int) -> None:
    # Address selector: IPv4 literal -> ATYP 1, IPv6 literal -> ATYP 4, else domain -> ATYP 3.
    if _is_ipv4_literal(host):
        atyp = 0x01
        addr = socket.inet_aton(host)
    elif _is_ipv6_literal(host):
        atyp = 0x04
        addr = socket.inet_pton(socket.AF_INET6, host)
    else:
        encoded = host.encode("utf-8")
        if len(encoded) > 255:
            raise ProxyError("SOCKS5 destination hostname is too long",
                             kind=endpoint.kind, phase="connect-command")
        atyp = 0x03
        addr = bytes([len(encoded)]) + encoded
    request = bytes([0x05, 0x01, 0x00, atyp]) + addr + struct.pack("!H", port)
    sock.sendall(request)

    # Reply: VER, REP, RSV, ATYP, then the bound address (variable) and 2 port bytes. The bound
    # address must be consumed exactly, otherwise the tunnelled stream is misaligned.
    header = _recv_exact(sock, 4, kind=endpoint.kind, phase="connect-command")
    version, rep, _rsv, rep_atyp = header[0], header[1], header[2], header[3]
    if version != 0x05:
        raise ProxyError(f"proxy sent an invalid SOCKS5 reply version {version}",
                         kind=endpoint.kind, phase="connect-command")
    if rep != 0x00:
        detail = _SOCKS5_REP.get(rep, f"unknown reply code {rep}")
        raise ProxyError(f"SOCKS5 connect to {host}:{port} failed: {detail}",
                         kind=endpoint.kind, phase="connect-command")
    _socks5_consume_bndsock(rep_atyp, sock, endpoint.kind)


def _socks5_consume_bndsock(rep_atyp: int, sock: socket.socket, kind: str) -> None:
    """Read the bound address + port after a successful SOCKS5 reply, exactly as many bytes."""
    if rep_atyp == 0x01:
        _recv_exact(sock, 4 + 2, kind=kind, phase="connect-command")
    elif rep_atyp == 0x04:
        _recv_exact(sock, 16 + 2, kind=kind, phase="connect-command")
    elif rep_atyp == 0x03:
        length_byte = _recv_exact(sock, 1, kind=kind, phase="connect-command")
        domain_len = length_byte[0]
        _recv_exact(sock, domain_len + 2, kind=kind, phase="connect-command")
    else:
        raise ProxyError(f"proxy returned an unknown SOCKS5 bound address type {rep_atyp}",
                         kind=kind, phase="connect-command")


# --------------------------------------------------------------------------- tunneled connection

def tunneled_connection(parts: "UrlParts", endpoint: ProxyEndpoint, *, timeout: float,
                        ssl_context: ssl.SSLContext | None = None
                        ) -> http.client.HTTPConnection:
    """An ``http.client`` connection whose ``connect()`` tunnels to ``parts`` through *endpoint*.

    This is what the download engine uses for the SOCKS kinds (and for an ``https`` proxy, which
    needs TLS to the proxy itself): it returns a ready-to-use connection object with NO socket
    opened yet.  On the first request ``connect()`` calls :func:`open_tunnel` to the destination
    ``parts.host``:``parts.port`` and, for an ``https`` scheme, wraps the tunnel in TLS with the
    SNI/verification set to the **origin** host (never the proxy).

    The request target the caller sends must be ORIGIN-FORM: the tunnel already points at the
    destination, so an absolute URI would be wrong.  That decision lives in the engine, not here.

    Like ``_Closing*Connection`` in the engine, a failed connect clears any half-open socket from
    the object before re-raising: ``HTTPConnection.connect`` can leave ``self.sock`` attached to a
    tunnelled or wrapped socket that never completed, and ``abort()``/``close()`` would then race
    or leak it.  The helper imports nothing from ``amdownloader.engine``.
    """
    _require_endpoint(endpoint)
    is_https = parts.scheme == "https"
    base: type[http.client.HTTPConnection] = (
        http.client.HTTPSConnection if is_https else http.client.HTTPConnection)
    origin_host = parts.host
    origin_port = parts.port
    context = ssl_context

    class _TunneledConnection(base):  # type: ignore[misc, valid-type]
        def connect(self) -> None:
            try:
                raw = open_tunnel(endpoint, origin_host, origin_port, timeout)
                # Assign the tunnel socket first so a TLS-wrap failure still has a tracked socket
                # for the guard below to close (mirrors _Closing*Connection in the engine).
                self.sock = raw
                if is_https:
                    wrap_ctx = context or ssl.create_default_context()
                    self.sock = wrap_ctx.wrap_socket(raw, server_hostname=origin_host)
            except BaseException:
                sock, self.sock = self.sock, None
                if sock is not None:
                    _safe_close(sock)
                raise

    conn = _TunneledConnection(origin_host, origin_port, timeout=timeout)
    return conn


# --------------------------------------------------------------------------- urllib opener

def opener_for(endpoint: ProxyEndpoint | _Direct | None, timeout: float = 30.0,
               context: ssl.SSLContext | None = None) -> urllib.request.OpenerDirector:
    """A ``urllib`` opener that routes both plain and TLS requests through :func:`open_tunnel`.

    Built so the self-updater can reuse this transport without any further plumbing. Key
    guarantees:

    * ``ProxyHandler({})`` is installed so environment proxies are never applied a second time
      (the tunnel is our only proxy).
    * The HTTPS path sets ``server_hostname`` to the **destination** host, not the proxy host,
      giving correct SNI and certificate verification.
    * Nothing raises on construction and no network I/O happens until a request is opened.
    * Certificate verification is never disabled.

    ``None`` (auto) and :data:`DIRECT` both yield a direct opener with environment proxies
    suppressed; only a real :class:`ProxyEndpoint` tunnels.
    """
    if not isinstance(endpoint, ProxyEndpoint):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    http_class = _make_http_connection_class(endpoint, timeout)
    https_class = _make_https_connection_class(endpoint, timeout)

    http_handler = _TunnelHTTPHandler(http_class)
    https_handler = _TunnelHTTPSHandler(https_class, context, timeout)

    # ``ProxyHandler({})`` plus subclassing HTTP/HTTPSHandler makes build_opener drop the
    # default (env-reading) HTTP, HTTPS and Proxy handlers, so nothing else can re-route us.
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        http_handler,
        https_handler,
    )


def _make_http_connection_class(endpoint: ProxyEndpoint, timeout: float) -> type[http.client.HTTPConnection]:  # noqa: E501
    class _TunnelHTTP(http.client.HTTPConnection):
        def connect(self) -> None:  # pragma: no cover - exercised via opener_for tests
            self.sock = open_tunnel(endpoint, self.host, self.port, timeout)

    return _TunnelHTTP


def _make_https_connection_class(endpoint: ProxyEndpoint,
                                 timeout: float) -> type[http.client.HTTPSConnection]:
    class _TunnelHTTPS(http.client.HTTPSConnection):
        def connect(self) -> None:  # pragma: no cover - exercised via opener_for SNI test
            raw = open_tunnel(endpoint, self.host, self.port, timeout)
            # self.host is the ORIGIN host (urllib resolved the request against it), so the TLS
            # handshake advertises SNI and verifies the certificate for the real destination.
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)

    return _TunnelHTTPS


class _TunnelHTTPHandler(urllib.request.HTTPHandler):
    """HTTPHandler that uses a tunnel-dialing connection class instead of a direct one."""

    def __init__(self, http_class: type[http.client.HTTPConnection]) -> None:
        super().__init__()
        self._http_class = http_class

    def http_open(self, req: urllib.request.Request) -> urllib.request.addinfourl:  # noqa: ANN001
        return self.do_open(self._http_class, req)


class _TunnelHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPSHandler that tunnels then wraps TLS with the origin SNI/verification."""

    def __init__(self, https_class: type[http.client.HTTPSConnection],
                 context: ssl.SSLContext | None, timeout: float) -> None:
        super().__init__(context=context)
        self._https_class = https_class
        self._timeout = timeout

    def https_open(self, req: urllib.request.Request) -> urllib.request.addinfourl:  # noqa: ANN001
        return self.do_open(self._https_class, req, context=self._context)
