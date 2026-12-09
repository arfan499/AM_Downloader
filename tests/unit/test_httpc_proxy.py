"""Explicit-proxy routing through the download engine (``HttpConnection``).

Every test is hermetic: servers bind ``127.0.0.1:0``, run on daemon threads, and are shut down /
joined in ``tearDown``.  No sleeps longer than a bounded ``SHORT`` wait, no internet.

The fake proxies are written in the same style as ``tests/unit/test_proxy.py`` (raw ``socket`` +
``threading``).  A fake HTTP proxy answers a forward request directly with a canned body, which is
exactly what a real forward proxy does on the client-facing socket once it has fetched the origin.
"""

from __future__ import annotations

import base64
import http.server
import select
import socket
import struct
import threading
import unittest

from amdownloader.engine.errors import TransientError
from amdownloader.engine.httpc import HttpConnection, ProxyConfig, proxy_from_env
from amdownloader.util.proxy import parse_spec

HOST = "127.0.0.1"
SHORT = 5.0


def _expected_basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")


# --------------------------------------------------------------------------- byte helpers

def _recv_n(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        part = sock.recv(count - len(buf))
        if not part:
            raise AssertionError("fake server: client closed early")
        buf += part
    return bytes(buf)


def _read_head(sock: socket.socket) -> bytes:
    buf = bytearray()
    while not buf.endswith(b"\r\n\r\n"):
        byte = sock.recv(1)
        if not byte:
            break
        buf += byte
    return bytes(buf)


def _read_line(sock: socket.socket) -> bytes:
    buf = bytearray()
    while True:
        byte = sock.recv(1)
        if not byte or byte == b"\x00":
            break
        buf += byte
    return bytes(buf)


def _relay(a: socket.socket, b: socket.socket) -> None:
    """Pump bytes both ways until either side closes (bounded by ``SHORT`` per select)."""
    try:
        while True:
            try:
                readable, _, _ = select.select([a, b], [], [], SHORT)
            except OSError:
                return
            if not readable:
                return
            for sock in readable:
                try:
                    data = sock.recv(4096)
                except OSError:
                    return
                other = b if sock is a else a
                if not data:
                    return
                try:
                    other.sendall(data)
                except OSError:
                    return
    finally:
        for sock in (a, b):
            try:
                sock.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- fake server

class _FakeServer(threading.Thread):
    """A single-threaded fake proxy; ``handle(conn, server)`` runs once per accepted connection.

    ``shutdown()`` wakes ``accept()`` with a throwaway connection so ``join()`` returns.  A
    ``connections`` counter proves "never contacted the proxy" cases.
    """

    def __init__(self, handle, name: str = "fake") -> None:
        super().__init__(daemon=True, name=name)
        self._listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen.bind((HOST, 0))
        self._listen.listen(8)
        self.port = self._listen.getsockname()[1]
        self._handle = handle
        self._shut = threading.Event()
        self.error: BaseException | None = None
        self.connections = 0
        self.received = bytearray()
        self.handshakes = 0
        self.creds: tuple[bytes, bytes] | None = None

    def run(self) -> None:  # noqa: D102
        while not self._shut.is_set():
            try:
                conn, _addr = self._listen.accept()
            except OSError:
                break
            if self._shut.is_set():
                conn.close()
                break
            conn.settimeout(SHORT)
            self.connections += 1
            try:
                self._handle(conn, self)
            except BaseException as exc:  # recorded, asserted in tearDown
                if self.error is None:
                    self.error = exc
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def shutdown(self) -> None:
        self._shut.set()
        try:
            wake = socket.create_connection((HOST, self.port), timeout=SHORT)
            wake.close()
        except OSError:
            pass
        try:
            self._listen.close()
        except OSError:
            pass
        self.join(timeout=SHORT)


# --------------------------------------------------------------------------- origin server

class _OriginServer:
    """A real ``http.server`` on 127.0.0.1:0 that records the request target it receives."""

    def __init__(self, body: bytes = b"origin-body-12345",
                 redirect_to: str | None = None) -> None:
        self.paths: list[str] = []
        self._body = body
        self._redirect = redirect_to
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                outer.paths.append(self.path)
                if outer._redirect is not None:
                    self.send_response(302)
                    self.send_header("Location", outer._redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(outer._body)))
                self.end_headers()
                self.wfile.write(outer._body)

            def log_message(self, *_args: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_args: object) -> None:
                # The client aborts a keep-alive/tunnelled connection on close; that is expected
                # in these proxy tests and must not spray ConnectionReset tracebacks on stderr.
                pass

        self._httpd = Server((HOST, 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self.thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str = "/") -> str:
        return f"http://{HOST}:{self.port}{path}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self.thread.join(timeout=SHORT)


# --------------------------------------------------------------------------- base

class _ProxyEngineBase(unittest.TestCase):
    def setUp(self) -> None:
        self._fakes: list[_FakeServer] = []
        self._origins: list[_OriginServer] = []

    def add_fake(self, handle, name: str = "fake") -> _FakeServer:
        server = _FakeServer(handle, name=name)
        self._fakes.append(server)
        server.start()
        return server

    def add_origin(self, **kwargs: object) -> _OriginServer:
        origin = _OriginServer(**kwargs)  # type: ignore[arg-type]
        self._origins.append(origin)
        return origin

    def tearDown(self) -> None:
        for origin in self._origins:
            origin.close()
        for fake in self._fakes:
            fake.shutdown()
            self.assertIsNone(fake.error, f"fake server raised: {fake.error!r}")


# --------------------------------------------------------------------------- fake proxy handlers

def forward_proxy_handler(conn: socket.socket, server: _FakeServer) -> None:
    """A plain HTTP forward proxy: record the request head, reply with a canned body."""
    head = _read_head(conn)
    server.received += head
    body = b"hello-through-proxy"
    conn.sendall(
        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body))
    conn.sendall(body)


def connect_echo_handler(conn: socket.socket, server: _FakeServer) -> None:
    """HTTP proxy that answers CONNECT, then echoes tunnel bytes (no TLS termination)."""
    head = _read_head(conn)
    server.received += head
    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    try:
        while True:
            data = conn.recv(4096)
            if not data:
                break
            conn.sendall(data)
    except OSError:
        pass


def _socks5_relay(want_auth: bool):
    def handler(conn: socket.socket, server: _FakeServer) -> None:
        ver, nmethods = _recv_n(conn, 2)
        methods = _recv_n(conn, nmethods)
        if ver != 5:
            raise AssertionError(f"bad socks5 greeting version {ver}")
        server.handshakes += 1
        if want_auth:
            if 2 not in methods:
                raise AssertionError("client did not offer user/pass auth")
            conn.sendall(b"\x05\x02")
            subver, ulen = _recv_n(conn, 2)
            user = _recv_n(conn, ulen)
            plen = _recv_n(conn, 1)[0]
            pw = _recv_n(conn, plen)
            if subver != 1:
                raise AssertionError(f"bad RFC1929 subnegotiation version {subver}")
            server.creds = (user, pw)
            conn.sendall(b"\x01\x00")
        else:
            conn.sendall(b"\x05\x00")
        ver, cmd, _rsv, atyp = _recv_n(conn, 4)
        if atyp == 1:
            host = socket.inet_ntoa(_recv_n(conn, 4))
        elif atyp == 3:
            length = _recv_n(conn, 1)[0]
            host = _recv_n(conn, length).decode()
        elif atyp == 4:
            host = socket.inet_ntop(socket.AF_INET6, _recv_n(conn, 16))
        else:
            raise AssertionError(f"unknown ATYP {atyp}")
        port = struct.unpack("!H", _recv_n(conn, 2))[0]
        upstream = socket.create_connection((host, port), timeout=SHORT)
        conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + b"\x00\x00")
        _relay(conn, upstream)

    return handler


def socks4_relay_handler(conn: socket.socket, server: _FakeServer) -> None:
    """SOCKS4/4a relay. A real IPv4 destination uses plain SOCKS4; 0.0.0.1 means 4a + hostname."""
    header = _recv_n(conn, 8)
    if header[0] != 4 or header[1] != 1:
        raise AssertionError(f"not a SOCKS4 connect request: {header[:2]!r}")
    port = struct.unpack("!H", header[2:4])[0]
    ip = header[4:8]
    _read_line(conn)  # user-id, null terminated (empty when no credentials)
    if ip == b"\x00\x00\x00\x01":
        host = _read_line(conn).decode()  # SOCKS4a: hostname follows the user-id
    else:
        host = socket.inet_ntoa(ip)
    server.handshakes += 1
    upstream = socket.create_connection((host, port), timeout=SHORT)
    conn.sendall(b"\x00\x5a\x00\x00\x00\x00\x00\x00")  # CD=0x5A granted
    _relay(conn, upstream)


# --------------------------------------------------------------------------- a. plain http via http proxy
class ForwardHttpTests(_ProxyEngineBase):
    def test_absolute_uri_and_proxy_authorization(self) -> None:
        proxy = self.add_fake(forward_proxy_handler, name="forward")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"http://user:pass@{HOST}:{proxy.port}")
        try:
            response = client.request("GET", "http://example.test/file")
            self.assertEqual(response.read(), b"hello-through-proxy")
        finally:
            client.close()
        head = bytes(proxy.received).decode("latin-1")
        self.assertIn("GET http://example.test/file HTTP/1.1", head)  # absolute-URI target
        self.assertIn("Proxy-Authorization: " + _expected_basic("user", "pass"), head)
        self.assertGreaterEqual(proxy.connections, 1)


# --------------------------------------------------------------------------- b. https via http proxy (CONNECT)
class HttpsConnectTests(_ProxyEngineBase):
    def test_connect_line_and_auth_header(self) -> None:
        proxy = self.add_fake(connect_echo_handler, name="connect")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"http://user:pass@{HOST}:{proxy.port}")
        try:
            # The fake echoes the ClientHello back, so the TLS handshake cannot complete.  That
            # failure is expected and irrelevant: we assert only what left the client's CONNECT.
            with self.assertRaises((TransientError, OSError)):
                client.request("GET", "https://example.test/secure")
        finally:
            client.close()
        head = bytes(proxy.received).decode("latin-1")
        self.assertIn("CONNECT example.test:443 HTTP/1.1", head)
        self.assertIn("Proxy-Authorization: " + _expected_basic("user", "pass"), head)


# --------------------------------------------------------------------------- c. socks tunnels to a real origin
class SocksTunnelTests(_ProxyEngineBase):
    def test_socks5_with_auth_origin_form_and_body(self) -> None:
        origin = self.add_origin(body=b"socks-five-body")
        proxy = self.add_fake(_socks5_relay(want_auth=True), name="socks5")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"socks5://bob:pw@{HOST}:{proxy.port}")
        try:
            response = client.request("GET", origin.url("/file"))
            self.assertEqual(response.read(), b"socks-five-body")
            # Verify (not assume) that the tunnel socket lives inside the connection object, so
            # abort()/close() keep working for the socks path via getattr(conn, "sock", None).
            self.assertIsNotNone(client._conn)
            self.assertIsNotNone(getattr(client._conn, "sock", None))
        finally:
            client.close()
        self.assertIsNone(client._conn)  # close() detached it (socket owned by the conn object)
        self.assertEqual(proxy.creds, (b"bob", b"pw"))
        self.assertEqual(proxy.handshakes, 1)
        self.assertEqual(origin.paths, ["/file"])  # origin-form, never an absolute URI

    def test_socks4a_without_credentials(self) -> None:
        origin = self.add_origin(body=b"socks-four-body")
        proxy = self.add_fake(socks4_relay_handler, name="socks4a")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"socks4a://{HOST}:{proxy.port}")
        try:
            response = client.request("GET", origin.url("/data"))
            self.assertEqual(response.read(), b"socks-four-body")
        finally:
            client.close()
        self.assertEqual(proxy.handshakes, 1)
        self.assertEqual(origin.paths, ["/data"])


# --------------------------------------------------------------------------- d. explicit direct wins over env
class DirectTests(_ProxyEngineBase):
    def test_direct_never_contacts_proxy(self) -> None:
        origin = self.add_origin(body=b"direct-body")
        proxy = self.add_fake(forward_proxy_handler, name="should-not-be-used")
        client = HttpConnection(
            timeout=SHORT, environ={f"http_proxy": f"http://{HOST}:{proxy.port}"},
            proxy="direct")
        try:
            response = client.request("GET", origin.url("/x"))
            self.assertEqual(response.read(), b"direct-body")
        finally:
            client.close()
        self.assertEqual(proxy.connections, 0)  # proxy "direct" overrides the environment
        self.assertEqual(origin.paths, ["/x"])  # reached origin directly


# --------------------------------------------------------------------------- e. env proxy still honoured
class EnvRegressionTests(_ProxyEngineBase):
    def test_empty_proxy_still_uses_environment(self) -> None:
        proxy = self.add_fake(forward_proxy_handler, name="env")
        client = HttpConnection(timeout=SHORT, environ={"http_proxy": f"http://{HOST}:{proxy.port}"},
                                proxy="")
        try:
            response = client.request("GET", "http://example.test/file")
            self.assertEqual(response.read(), b"hello-through-proxy")
        finally:
            client.close()
        self.assertGreaterEqual(proxy.connections, 1)
        self.assertIn("GET http://example.test/file HTTP/1.1",
                      bytes(proxy.received).decode("latin-1"))


# --------------------------------------------------------------------------- f. invalid spec never crashes
class InvalidSpecTests(_ProxyEngineBase):
    def test_bad_port_falls_back_and_records_diagnostic_without_password(self) -> None:
        origin = self.add_origin(body=b"still-works")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy="http://h:notaport", proxy_password="sesame-open")
        self.assertIsNotNone(client.proxy_error)
        self.assertIn("port", client.proxy_error.lower())
        self.assertNotIn("sesame-open", client.proxy_error)
        try:
            response = client.request("GET", origin.url("/"))
            self.assertEqual(response.read(), b"still-works")  # still downloads directly
        finally:
            client.close()

    def test_scheme_only_reports_reason(self) -> None:
        client = HttpConnection(timeout=SHORT, environ={}, proxy="socks5://")
        self.assertIsNotNone(client.proxy_error)
        self.assertIn("host", client.proxy_error.lower())
        client.close()


# --------------------------------------------------------------------------- g. password precedence
class PasswordPrecedenceTests(_ProxyEngineBase):
    def test_separate_password_used_when_spec_has_none(self) -> None:
        proxy = self.add_fake(forward_proxy_handler, name="pw1")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"http://alice@{HOST}:{proxy.port}",
                                proxy_password="sesame-open")
        try:
            client.request("GET", "http://example.test/file")
        finally:
            client.close()
        head = bytes(proxy.received).decode("latin-1")
        self.assertIn("Proxy-Authorization: " + _expected_basic("alice", "sesame-open"), head)

    def test_spec_password_when_no_separate_password(self) -> None:
        proxy = self.add_fake(forward_proxy_handler, name="pw2")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"http://alice:innerpw@{HOST}:{proxy.port}")
        try:
            client.request("GET", "http://example.test/file")
        finally:
            client.close()
        head = bytes(proxy.received).decode("latin-1")
        self.assertIn("Proxy-Authorization: " + _expected_basic("alice", "innerpw"), head)

    def test_both_present_separate_password_wins(self) -> None:
        # Pins the upstream contract from the brief: ``password = proxy_password or endpoint.password``.
        # (The prose in task item 5g says "the spec's own password wins", which contradicts that
        # literal replace() expression; the expression in item 2 is the authoritative contract, so
        # the separately supplied password wins here. Reported to the orchestrator.)
        proxy = self.add_fake(forward_proxy_handler, name="pw3")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"http://alice:innerpw@{HOST}:{proxy.port}",
                                proxy_password="outerpw")
        try:
            client.request("GET", "http://example.test/file")
        finally:
            client.close()
        head = bytes(proxy.received).decode("latin-1")
        self.assertIn("Proxy-Authorization: " + _expected_basic("alice", "outerpw"), head)
        self.assertNotIn("innerpw", head)


# --------------------------------------------------------------------------- h. redirect re-opens the tunnel
class RedirectThroughSocksTests(_ProxyEngineBase):
    def test_redirect_opens_second_handshake_per_destination(self) -> None:
        target = self.add_origin(body=b"final-body")
        first = self.add_origin(redirect_to=target.url("/landing"))
        proxy = self.add_fake(_socks5_relay(want_auth=False), name="socks5-redirect")
        client = HttpConnection(timeout=SHORT, environ={},
                                proxy=f"socks5://{HOST}:{proxy.port}")
        try:
            response = client.request("GET", first.url("/start"))
            self.assertEqual(response.read(), b"final-body")
        finally:
            client.close()
        # Two destinations (two different ports) -> two independent SOCKS tunnels.
        self.assertEqual(proxy.handshakes, 2)
        self.assertEqual(first.paths, ["/start"])
        self.assertEqual(target.paths, ["/landing"])


# --------------------------------------------------------------------------- shims survive
class ShimTests(unittest.TestCase):
    def test_proxy_config_and_proxy_from_env_still_work(self) -> None:
        # update.py imports ProxyConfig/_parse_proxy/proxy_from_env; the engine keeps them.
        self.assertEqual(ProxyConfig("h", 1).authorization(), {})
        self.assertEqual(ProxyConfig("h", 1, "Basic x").authorization(),
                         {"Proxy-Authorization": "Basic x"})
        proxy = proxy_from_env("http://example.com/x",
                               {"http_proxy": f"http://{HOST}:3128"})
        self.assertIsNotNone(proxy)
        assert proxy is not None
        self.assertEqual(proxy.port, 3128)

    def test_socks_env_value_parses_to_endpoint(self) -> None:
        endpoint = parse_spec(f"socks5://u:p@{HOST}:1080")
        self.assertEqual(endpoint.kind, "socks5")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
