"""Proxy transport tests: parsing plus byte-exact handshake fakes on 127.0.0.1.

No real internet. Every server binds 127.0.0.1:0, runs on a daemon thread, and is joined in
tearDown (shutdown() unblocks its accept() with a throwaway connection). No test sleeps for
thread startup because the listen socket is bound in the constructor, before start().
"""

from __future__ import annotations

import socket
import struct
import threading
import unittest
import urllib.error
import urllib.request

from amdownloader.util.proxy import (
    DIRECT,
    ProxyEndpoint,
    ProxyError,
    connect_socket,
    normalise_spec,
    open_tunnel,
    opener_for,
    parse_spec,
)

HOST = "127.0.0.1"
SHORT_TIMEOUT = 5.0


# --------------------------------------------------------------------------- server test harness

def _recv_n(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        part = sock.recv(count - len(buf))
        if not part:
            raise AssertionError("fake server: client closed early")
        buf += part
    return bytes(buf)


def _read_head(sock: socket.socket) -> bytes:
    """Read a CRLF-terminated request head one byte at a time (small, so this is fine)."""
    buf = bytearray()
    while not buf.endswith(b"\r\n\r\n"):
        byte = sock.recv(1)
        if not byte:
            break
        buf += byte
    return bytes(buf)


class _FakeServer(threading.Thread):
    """A single-connection-per-iteration fake proxy; joined and closed in tearDown.

    ``handle`` is called once per accepted connection with ``(conn, server)``. The accept loop
    is shut down by ``shutdown()`` which sets a flag and wakes ``accept()`` with a throwaway
    connection, so ``join()`` always returns.
    """

    def __init__(self, handle, name: str = "fake") -> None:
        super().__init__(daemon=True, name=name)
        self._listen = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listen.bind((HOST, 0))
        self._listen.listen(4)
        self.port = self._listen.getsockname()[1]
        self._handle = handle
        self._shut = threading.Event()
        self.error: BaseException | None = None
        self.received = bytearray()

    def run(self) -> None:  # noqa: D102
        while not self._shut.is_set():
            try:
                conn, _addr = self._listen.accept()
            except OSError:
                break
            if self._shut.is_set():
                conn.close()
                break
            conn.settimeout(SHORT_TIMEOUT)
            try:
                self._handle(conn, self)
            except BaseException as exc:  # recorded, asserted by the test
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
            wake = socket.create_connection((HOST, self.port), timeout=SHORT_TIMEOUT)
            wake.close()
        except OSError:
            pass
        try:
            self._listen.close()
        except OSError:
            pass
        self.join(timeout=SHORT_TIMEOUT)


class _ProxyTestBase(unittest.TestCase):
    """Tracks servers/sockets so tearDown always cleans them, whatever a test asserted."""

    def setUp(self) -> None:
        self._servers: list[_FakeServer] = []
        self._sockets: list[socket.socket] = []

    def add_server(self, handle, name: str = "fake") -> _FakeServer:
        server = _FakeServer(handle, name=name)
        self._servers.append(server)
        server.start()
        return server

    def track(self, sock: socket.socket) -> socket.socket:
        self._sockets.append(sock)
        return sock

    def endpoint(self, kind: str, server: _FakeServer, **creds: str) -> ProxyEndpoint:
        return ProxyEndpoint(kind=kind, host=HOST, port=server.port, **creds)

    def tearDown(self) -> None:
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        for server in self._servers:
            server.shutdown()
            self.assertIsNone(server.error, f"fake server raised: {server.error!r}")


# --------------------------------------------------------------------------- 1. parse_spec

class ParseSpecTests(unittest.TestCase):
    def test_every_kind(self) -> None:
        for kind in ("http", "https", "socks4", "socks4a", "socks5"):
            endpoint = parse_spec(f"{kind}://proxy.test:3128")
            self.assertEqual(endpoint.kind, kind)
            self.assertEqual(endpoint.host, "proxy.test")
            self.assertEqual(endpoint.port, 3128)

    def test_default_ports(self) -> None:
        self.assertEqual(parse_spec("http://h").port, 8080)
        self.assertEqual(parse_spec("https://h").port, 8080)
        for socks in ("socks4", "socks4a", "socks5"):
            self.assertEqual(parse_spec(f"{socks}://h").port, 1080)

    def test_socks5h_alias(self) -> None:
        endpoint = parse_spec("socks5h://proxy.test:1080")
        self.assertEqual(endpoint.kind, "socks5")
        self.assertEqual(endpoint.host, "proxy.test")

    def test_host_only_becomes_http(self) -> None:
        endpoint = parse_spec("host:1080")
        self.assertEqual(endpoint.kind, "http")
        self.assertEqual(endpoint.host, "host")
        self.assertEqual(endpoint.port, 1080)

    def test_scheme_case_insensitive(self) -> None:
        self.assertEqual(parse_spec("SOCKS5://H:1080").kind, "socks5")
        self.assertEqual(parse_spec("socks5://H:1080").host, "h")  # host lower-cased

    def test_creds_plain(self) -> None:
        endpoint = parse_spec("http://alice:s3cret@proxy.test:8080")
        self.assertEqual(endpoint.username, "alice")
        self.assertEqual(endpoint.password, "s3cret")

    def test_creds_url_encoded_password_with_at_and_colon(self) -> None:
        # "p@ss:w/o" must be percent-encoded in the URL (@ -> %40, : -> %3A) and survive decode.
        endpoint = parse_spec("socks5://user:p%40ss%3Aw%2Fo@proxy.test:1080")
        self.assertEqual(endpoint.username, "user")
        self.assertEqual(endpoint.password, "p@ss:w/o")

    def test_bare_user_empty_password(self) -> None:
        endpoint = parse_spec("u@proxy.test:1080")
        self.assertEqual(endpoint.kind, "http")
        self.assertEqual(endpoint.username, "u")
        self.assertEqual(endpoint.password, "")

    def test_automatic_words_return_none(self) -> None:
        for word in ("", "   ", "auto", "AUTO", "system", "System"):
            self.assertIsNone(parse_spec(word), msg=word)

    def test_direct_words_return_sentinel_identity(self) -> None:
        for word in ("direct", "Direct", "NONE", "off"):
            self.assertIs(parse_spec(word), DIRECT, msg=word)

    def test_rejections(self) -> None:
        cases = {
            "socks5://:1080": "no host",
            "http://host:0": "out of range",
            "http://host:70000": "out of range",
            "http://host:abc": "not a number",
            "ftp://host:21": "unknown",
            "http://ho st:1080": "whitespace",
            "http://host:999999": "out of range",
        }
        for raw, reason in cases.items():
            with self.assertRaises(ValueError, msg=f"{raw} should be rejected ({reason})"):
                parse_spec(raw)


# --------------------------------------------------------------------------- 2. normalise_spec

class NormaliseSpecTests(unittest.TestCase):
    def test_auto_is_empty(self) -> None:
        self.assertEqual(normalise_spec(""), "")
        self.assertEqual(normalise_spec("auto"), "")
        self.assertEqual(normalise_spec("system"), "")

    def test_direct(self) -> None:
        self.assertEqual(normalise_spec("direct"), "direct")
        self.assertEqual(normalise_spec("none"), "direct")

    def test_password_dropped_username_kept(self) -> None:
        self.assertEqual(normalise_spec("socks5://u:p@proxy.test:1080"),
                         "socks5://u@proxy.test:1080")

    def test_username_is_percent_encoded(self) -> None:
        self.assertEqual(normalise_spec("socks5://a%40b@proxy.test:1080"),
                         "socks5://a%40b@proxy.test:1080")

    def test_canonical_ports_always_written(self) -> None:
        self.assertEqual(normalise_spec("socks5://proxy.test"), "socks5://proxy.test:1080")
        self.assertEqual(normalise_spec("http://proxy.test"), "http://proxy.test:8080")

    def test_normalise_of_direct_sentinel_string(self) -> None:
        self.assertEqual(normalise_spec("off"), "direct")


# --------------------------------------------------------------------------- 3. no leaks

class NoSecretLeakTests(unittest.TestCase):
    def _endpoint(self) -> ProxyEndpoint:
        return ProxyEndpoint(kind="http", host="proxy.test", port=8080,
                             username="alice", password="sup3rs3cr3t")

    def test_display_has_no_credentials(self) -> None:
        display = self._endpoint().display
        self.assertEqual(display, "http://proxy.test:8080")
        self.assertNotIn("alice", display)
        self.assertNotIn("sup3rs3cr3t", display)

    def test_redacted_url_masks_password(self) -> None:
        redacted = self._endpoint().redacted_url
        self.assertNotIn("sup3rs3cr3t", redacted)
        self.assertIn("***", redacted)
        self.assertIn("alice", redacted)

    def test_auth_header_does_not_contain_plaintext_password(self) -> None:
        header = self._endpoint().auth_header
        self.assertTrue(header.startswith("Basic "))
        # base64 of the credential pair; the literal password substring is not present.
        self.assertNotIn("sup3rs3cr3t", header)

    def test_exception_message_never_contains_password(self) -> None:
        err = ProxyError("SOCKS5 proxy authentication was rejected",
                         kind="socks5", phase="auth")
        self.assertNotIn("sup3rs3cr3t", str(err))

    def test_auth_header_none_for_socks_and_missing_username(self) -> None:
        self.assertIsNone(ProxyEndpoint("socks5", "h", 1080, "u", "p").auth_header)
        self.assertIsNone(ProxyEndpoint("http", "h", 8080, None, None).auth_header)


# --------------------------------------------------------------------------- 4. SOCKS4 / SOCKS4a

class Socks4Tests(_ProxyTestBase):
    @staticmethod
    def _read_socks4_packet(conn: socket.socket) -> bytes:
        """Read a full SOCKS4/4a request: 8-byte header + userid\\0 + (4a) hostname\\0."""
        header = _recv_n(conn, 8)
        dst_is_sentinel = header[4:8] == b"\x00\x00\x00\x01"
        packet = bytearray(header)
        # user-id string (null terminated)
        while True:
            byte = conn.recv(1)
            packet += byte
            if byte == b"\x00":
                break
        if dst_is_sentinel:
            # SOCKS4a: hostname follows the user-id, also null terminated
            while True:
                byte = conn.recv(1)
                packet += byte
                if byte == b"\x00":
                    break
        return bytes(packet)

    def _echo_after_reply(self, conn: socket.socket, packet: bytes, server: _FakeServer) -> None:
        server.received += packet
        conn.sendall(b"\x00\x5a\x00\x00\x00\x00\x00\x00")  # VN=0 CD=0x5A granted
        conn.sendall(_recv_n(conn, 5))

    def test_socks4a_handshake_bytes_and_echo(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            packet = self._read_socks4_packet(conn)
            self._echo_after_reply(conn, packet, server)

        server = self.add_server(handler, name="socks4a")
        endpoint = parse_spec(f"socks4://{HOST}:{server.port}")
        self.assertEqual(endpoint.kind, "socks4")
        tunnel = self.track(open_tunnel(endpoint, "example.test", 9999, SHORT_TIMEOUT))
        got = bytes(server.received)
        # Exact SOCKS4a request bytes for a hostname destination with an empty user-id.
        expected = (bytes([4, 1]) + struct.pack("!H", 9999) + b"\x00\x00\x00\x01"
                    + b"\x00" + b"example.test" + b"\x00")
        self.assertEqual(got, expected)
        # The returned socket continues exactly after the 8-byte reply: 5-byte echo is aligned.
        tunnel.sendall(b"hello")
        self.assertEqual(_recv_n(tunnel, 5), b"hello")

    def test_socks4_ipv4_literal_uses_no_hostname(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            packet = self._read_socks4_packet(conn)
            self._echo_after_reply(conn, packet, server)

        server = self.add_server(handler, name="socks4")
        endpoint = parse_spec(f"socks4://{HOST}:{server.port}")
        tunnel = self.track(open_tunnel(endpoint, "203.0.113.7", 443, SHORT_TIMEOUT))
        got = bytes(server.received)
        # Plain SOCKS4: real IPv4 in the DSTIP field, no trailing hostname, no 0.0.0.1 sentinel.
        self.assertEqual(got[4:8], socket.inet_aton("203.0.113.7"))
        self.assertNotEqual(got[4:8], b"\x00\x00\x00\x01")
        self.assertNotIn(b"203.0.113.7", got[8:])  # hostname only appears in the SOCKS4a path
        tunnel.sendall(b"hello")
        self.assertEqual(_recv_n(tunnel, 5), b"hello")


# --------------------------------------------------------------------------- 5. SOCKS5

class Socks5Tests(_ProxyTestBase):
    # -- greeting builders shared by the fake servers ----------------------

    def _server_common(self, conn: socket.socket, server: _FakeServer, *, want_auth: bool,
                       reply_atyp: int, expect_atyp: int | None = None) -> None:
        ver, nmethods = _recv_n(conn, 2)
        methods = _recv_n(conn, nmethods)
        server.received += bytes([ver, nmethods]) + methods
        if ver != 5:
            raise AssertionError(f"bad socks5 greeting version {ver}")
        if want_auth:
            if 2 not in methods:
                raise AssertionError("client did not offer user/pass auth")
            conn.sendall(b"\x05\x02")
            self._do_password_subneg(conn, server)
        else:
            if methods != b"\x00":
                raise AssertionError(f"unexpected methods for no-auth: {methods!r}")
            conn.sendall(b"\x05\x00")
        # CONNECT request
        ver, cmd, rsv, atyp = _recv_n(conn, 4)
        server.received += bytes([ver, cmd, rsv, atyp])
        if expect_atyp is not None and atyp != expect_atyp:
            raise AssertionError(f"ATYP {atyp}, expected {expect_atyp}")
        self._read_socks5_addr(conn, atyp, server)
        _recv_n(conn, 2)  # the destination port bytes must be consumed so the echo aligns
        # success reply with a bound address of the requested type, then echo
        conn.sendall(b"\x05\x00\x00" + bytes([reply_atyp]) + self._bnd_for(reply_atyp))
        conn.sendall(_recv_n(conn, 3))

    @staticmethod
    def _read_socks5_addr(conn: socket.socket, atyp: int, server: _FakeServer) -> str:
        if atyp == 1:
            raw = _recv_n(conn, 4)
            server.received += raw
            return socket.inet_ntoa(raw)
        if atyp == 4:
            raw = _recv_n(conn, 16)
            server.received += raw
            return socket.inet_ntop(socket.AF_INET6, raw)
        if atyp == 3:
            length = _recv_n(conn, 1)[0]
            raw = _recv_n(conn, length)
            server.received += bytes([length]) + raw
            return raw.decode()
        raise AssertionError(f"unknown atyp {atyp}")

    @staticmethod
    def _bnd_for(atyp: int) -> bytes:
        if atyp == 1:
            return socket.inet_aton("0.0.0.0") + b"\x00\x00"
        if atyp == 4:
            return socket.inet_pton(socket.AF_INET6, "::") + b"\x00\x00"
        if atyp == 3:
            return b"\x09" + b"localhost" + b"\x00\x00"
        raise AssertionError(f"unknown bnd atyp {atyp}")

    @staticmethod
    def _do_password_subneg(conn: socket.socket, server: _FakeServer) -> None:
        ver, ulen = _recv_n(conn, 2)
        user = _recv_n(conn, ulen)
        plen = _recv_n(conn, 1)[0]
        pw = _recv_n(conn, plen)
        server.received += bytes([ver, ulen]) + user + bytes([plen]) + pw
        # echo back which creds arrived via a dedicated attribute
        server.creds = (user.decode(), pw.decode())  # type: ignore[attr-defined]
        conn.sendall(b"\x01\x00")

    # -- individual cases --------------------------------------------------

    def test_no_auth_domain_atyp3_reply_atyp3(self) -> None:
        server = self.add_server(
            lambda c, s: self._server_common(c, s, want_auth=False, reply_atyp=3,
                                             expect_atyp=3), name="socks5")
        endpoint = parse_spec(f"socks5://{HOST}:{server.port}")
        tunnel = self.track(open_tunnel(endpoint, "example.test", 80, SHORT_TIMEOUT))
        tunnel.sendall(b"abc")
        self.assertEqual(_recv_n(tunnel, 3), b"abc")
        self.assertEqual(server.received[:2], b"\x05\x01")  # greeting: 1 method offered

    def test_no_auth_ipv4_literal_atyp1(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            _recv_n(conn, 2 + 1)
            conn.sendall(b"\x05\x00")
            ver, cmd, rsv, atyp = _recv_n(conn, 4)
            addr = _recv_n(conn, 4)
            port = _recv_n(conn, 2)
            server.received += bytes([atyp]) + addr + port
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + b"\x00\x00")
            conn.sendall(_recv_n(conn, 3))

        server = self.add_server(handler, name="socks5")
        endpoint = parse_spec(f"socks5://{HOST}:{server.port}")
        tunnel = self.track(open_tunnel(endpoint, "127.0.0.1", 8080, SHORT_TIMEOUT))
        self.assertEqual(server.received[0], 1)                          # ATYP 1
        self.assertEqual(server.received[1:5], socket.inet_aton("127.0.0.1"))
        self.assertEqual(struct.unpack("!H", server.received[5:7])[0], 8080)
        tunnel.sendall(b"xyz")
        self.assertEqual(_recv_n(tunnel, 3), b"xyz")

    def test_ipv6_literal_atyp4_reply_atyp4(self) -> None:
        # Destination ::1 -> ATYP 4; server answers with an ATYP 4 bound address which the
        # client must consume exactly (proved by the following echo staying aligned).
        server = self.add_server(
            lambda c, s: self._server_common(c, s, want_auth=False, reply_atyp=4,
                                             expect_atyp=4), name="socks5")
        endpoint = parse_spec(f"socks5://{HOST}:{server.port}")
        tunnel = self.track(open_tunnel(endpoint, "::1", 80, SHORT_TIMEOUT))
        tunnel.sendall(b"qrs")
        self.assertEqual(_recv_n(tunnel, 3), b"qrs")

    def test_user_pass_auth_selects_method_2(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            ver, nmethods = _recv_n(conn, 2)
            methods = _recv_n(conn, nmethods)
            self.assertIn(2, methods)
            conn.sendall(b"\x05\x02")
            subver, ulen = _recv_n(conn, 2)
            user = _recv_n(conn, ulen)
            plen = _recv_n(conn, 1)[0]
            pw = _recv_n(conn, plen)
            server.creds = (subver, user.decode(), pw.decode())  # type: ignore[attr-defined]
            conn.sendall(b"\x01\x00")
            _recv_n(conn, 4)
            length = _recv_n(conn, 1)[0]
            _recv_n(conn, length + 2)
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + b"\x00\x00")
            conn.sendall(_recv_n(conn, 2))

        server = self.add_server(handler, name="socks5-auth")
        endpoint = parse_spec(f"socks5://bob:pw@{HOST}:{server.port}")
        tunnel = self.track(open_tunnel(endpoint, "example.test", 443, SHORT_TIMEOUT))
        subver, user, pw = server.creds  # type: ignore[attr-defined]
        self.assertEqual(subver, 1)            # RFC 1929 version
        self.assertEqual((user, pw), ("bob", "pw"))
        tunnel.sendall(b"ok")
        self.assertEqual(_recv_n(tunnel, 2), b"ok")

    def test_rep_05_connection_refused(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            _recv_n(conn, 2 + 1)
            conn.sendall(b"\x05\x00")
            _recv_n(conn, 4)
            length = _recv_n(conn, 1)[0]
            _recv_n(conn, length + 2)
            conn.sendall(b"\x05\x05\x00\x01" + socket.inet_aton("0.0.0.0") + b"\x00\x00")

        server = self.add_server(handler, name="socks5-refused")
        endpoint = parse_spec(f"socks5://{HOST}:{server.port}")
        with self.assertRaises(ProxyError) as ctx:
            open_tunnel(endpoint, "example.test", 80, SHORT_TIMEOUT)
        self.assertIn("refused", str(ctx.exception))
        self.assertEqual(ctx.exception.phase, "connect-command")

    def test_greeting_0xff_no_acceptable_methods(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            _recv_n(conn, 2 + 1)
            conn.sendall(b"\x05\xff")

        server = self.add_server(handler, name="socks5-0xff")
        endpoint = parse_spec(f"socks5://{HOST}:{server.port}")
        with self.assertRaises(ProxyError) as ctx:
            open_tunnel(endpoint, "example.test", 80, SHORT_TIMEOUT)
        self.assertIn("none of the offered", str(ctx.exception))
        self.assertEqual(ctx.exception.phase, "auth")


# --------------------------------------------------------------------------- 6. bad credentials

class Socks5AuthFailureTests(_ProxyTestBase):
    def test_wrong_credentials_phase_auth_password_absent(self) -> None:
        def clean_handler(conn: socket.socket, server: _FakeServer) -> None:
            ver, nmethods = _recv_n(conn, 2)
            methods = _recv_n(conn, nmethods)
            if 2 not in methods:
                raise AssertionError("client did not offer user/pass auth")
            conn.sendall(b"\x05\x02")
            subver, ulen = _recv_n(conn, 2)
            if subver != 1:
                raise AssertionError(f"RFC1929 version {subver}")
            _recv_n(conn, ulen)
            plen = _recv_n(conn, 1)[0]
            pw = _recv_n(conn, plen)
            server.received += pw  # the server holds it; the client's error must not
            conn.sendall(b"\x01\x01")  # 0x01 = generic authentication failure (RFC 1929)

        server = self.add_server(clean_handler, name="socks5-badauth")
        endpoint = parse_spec(f"socks5://alice:sesame-open@{HOST}:{server.port}")
        with self.assertRaises(ProxyError) as ctx:
            open_tunnel(endpoint, "example.test", 443, SHORT_TIMEOUT)
        exc = ctx.exception
        self.assertEqual(exc.phase, "auth")
        self.assertEqual(exc.kind, "socks5")
        self.assertNotIn("sesame-open", str(exc))
        self.assertNotIn("sesame-open", repr(exc))
        # sanity: the server really did receive the password (proves the test exercised auth)
        self.assertIn(b"sesame-open", bytes(server.received))


# --------------------------------------------------------------------------- 7. HTTP CONNECT

class HttpConnectTests(_ProxyTestBase):
    def _connect_server(self, conn: socket.socket, server: _FakeServer, reply: bytes) -> None:
        head = _read_head(conn)
        server.received += head
        conn.sendall(reply)

    def test_connect_success_preserves_first_tunnel_byte(self) -> None:
        sentinel = b"Z"
        reply = b"HTTP/1.1 200 Connection established\r\n\r\n" + sentinel
        server = self.add_server(
            lambda c, s: self._connect_server(c, s, reply), name="http-connect")
        endpoint = parse_spec(f"http://user:pass@{HOST}:{server.port}")
        tunnel = self.track(open_tunnel(endpoint, "example.test", 443, SHORT_TIMEOUT))
        head = bytes(server.received).decode("latin-1")
        self.assertIn("CONNECT example.test:443 HTTP/1.1", head)
        self.assertIn("Host: example.test:443", head)
        self.assertIn("Proxy-Authorization: Basic ", head)
        # Nothing after the reply head may be consumed: the first byte the caller reads is the
        # sentinel the server sent immediately after the CRLFCRLF.
        self.assertEqual(tunnel.recv(1), sentinel)

    def test_connect_non_2xx_maps_status(self) -> None:
        reply = b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n"
        server = self.add_server(
            lambda c, s: self._connect_server(c, s, reply), name="http-407")
        endpoint = parse_spec(f"http://{HOST}:{server.port}")
        with self.assertRaises(ProxyError) as ctx:
            open_tunnel(endpoint, "example.test", 80, SHORT_TIMEOUT)
        self.assertIn("407", str(ctx.exception))
        self.assertEqual(ctx.exception.phase, "connect-command")


# --------------------------------------------------------------------------- 8. opener_for

def _is_record_complete(data: bytes) -> bool:
    if len(data) < 5:
        return False
    record_len = (data[3] << 8) | data[4]
    return len(data) >= 5 + record_len


def _server_name_from_client_hello(data: bytes) -> str | None:
    """Parse just enough of a TLS ClientHello to read the SNI server_name. No crypto, no cert."""
    if len(data) < 5 or data[0] != 0x16:      # not a handshake record
        return None
    hs = data[5:]
    if len(hs) < 4 or hs[0] != 0x01:          # not a ClientHello message
        return None
    # ClientHello body starts after 4-byte handshake header: version(2)+random(32)
    pos = 4 + 2 + 32
    session_id_len = hs[pos]
    pos += 1 + session_id_len
    cs_len = (hs[pos] << 8) | hs[pos + 1]
    pos += 2 + cs_len
    comp_len = hs[pos]
    pos += 1 + comp_len
    ext_total = (hs[pos] << 8) | hs[pos + 1]
    pos += 2
    end = pos + ext_total
    while pos + 4 <= end:
        ext_type = (hs[pos] << 8) | hs[pos + 1]
        ext_len = (hs[pos + 2] << 8) | hs[pos + 3]
        body = hs[pos + 4:pos + 4 + ext_len]
        if ext_type == 0x0000:                # server_name
            list_len = (body[0] << 8) | body[1]
            name_type = body[2]
            name_len = (body[3] << 8) | body[4]
            if name_type == 0x00:             # host_name
                return body[5:5 + name_len].decode("ascii")
        pos += 4 + ext_len
    return None


class OpenerTests(_ProxyTestBase):
    def _plain_proxy(self, conn: socket.socket, server: _FakeServer) -> None:
        connect_head = _read_head(conn)
        server.received += connect_head
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        origin_head = _read_head(conn)
        server.origin_request = origin_head  # type: ignore[attr-defined]
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello")

    def test_http_body_through_tunnel(self) -> None:
        server = self.add_server(self._plain_proxy, name="opener-http")
        endpoint = parse_spec(f"http://{HOST}:{server.port}")
        opener = opener_for(endpoint, timeout=SHORT_TIMEOUT)
        self.track  # noop reference to keep base helper obvious
        with opener.open(f"http://data.example.test/report", timeout=SHORT_TIMEOUT) as resp:
            self.assertEqual(resp.read(), b"hello")
        origin = server.origin_request.decode("latin-1")  # type: ignore[attr-defined]
        # Through the tunnel the request must be ORIGIN-form ("/report"), not the absolute URI.
        self.assertIn("GET /report HTTP/1.1", origin)

    def test_https_opener_sends_destination_hostname_as_sni(self) -> None:
        destination = "secret.example.test"

        def handler(conn: socket.socket, server: _FakeServer) -> None:
            _read_head(conn)  # CONNECT
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            hello = b""
            try:
                while not _is_record_complete(hello):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    hello += chunk
            except OSError:
                pass
            server.hello = hello  # type: ignore[attr-defined]
            # Do NOT complete the handshake: the client's opener.open() will error, which is
            # expected. We only care about the SNI that left the client.

        server = self.add_server(handler, name="opener-sni")
        endpoint = parse_spec(f"http://{HOST}:{server.port}")
        opener = opener_for(endpoint, timeout=SHORT_TIMEOUT)
        with self.assertRaises((urllib.error.URLError, OSError)):
            opener.open(f"https://{destination}/", timeout=SHORT_TIMEOUT)
        self.assertIsNotNone(getattr(server, "hello", None), "no ClientHello captured")
        sni = _server_name_from_client_hello(server.hello)  # type: ignore[attr-defined]
        self.assertEqual(sni, destination)  # NOT the proxy host -> the classic bug is avoided

    def test_direct_and_none_yield_direct_opener(self) -> None:
        for sentinel in (DIRECT, None):
            opener = opener_for(sentinel, timeout=SHORT_TIMEOUT)
            self.assertIsInstance(opener, urllib.request.OpenerDirector)


# --------------------------------------------------------------------------- connect_socket

class ConnectSocketTests(_ProxyTestBase):
    def test_connect_socket_reaches_proxy(self) -> None:
        def handler(conn: socket.socket, server: _FakeServer) -> None:
            conn.sendall(_recv_n(conn, 3))

        server = self.add_server(handler, name="echo")
        endpoint = parse_spec(f"socks5://{HOST}:{server.port}")
        sock = self.track(connect_socket(endpoint, SHORT_TIMEOUT))
        sock.sendall(b"hey")
        self.assertEqual(_recv_n(sock, 3), b"hey")

    def test_connect_socket_unreachable_raises_proxy_error(self) -> None:
        # Bind then close a port to get a reliably-refused target.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind((HOST, 0))
        dead_port = probe.getsockname()[1]
        probe.close()
        endpoint = ProxyEndpoint(kind="http", host=HOST, port=dead_port)
        with self.assertRaises(ProxyError) as ctx:
            connect_socket(endpoint, SHORT_TIMEOUT)
        self.assertEqual(ctx.exception.phase, "connect")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
