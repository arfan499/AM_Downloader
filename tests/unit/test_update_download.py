"""Resumable, route-fault-tolerant self-update download (no real network).

Every test injects a fake ``transport`` in place of :func:`amdownloader.app.update.transport_fetch`
and a no-op ``sleep`` so retry/backoff is instant. Unless a test deliberately exercises the
fallback, it wraps the call in :func:`direct_only`, which pins proxy resolution to a single
direct route so the result never depends on the proxy state of the machine running the tests.
The fake records the routes and Range headers it was asked for, which is exactly what proves
resume, restart-on-200 and the direct <-> proxy fallback work.
"""

from __future__ import annotations

import contextlib
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from amdownloader.app import update
from amdownloader.engine.httpc import ProxyConfig
from amdownloader.util import proxy as proxy_util
from amdownloader.util import secrets

URL = "https://github.com/arfan499/AM_Downloader/releases/download/v0.5.1/AMDownloader-setup.zip"


def parse_range(header: str | None) -> tuple[int, int | None]:
    """``bytes=40-99`` -> ``(40, 99)``; ``bytes=40-`` -> ``(40, None)``."""
    if not header:
        return (0, None)
    match = re.match(r"bytes=(\d+)-(\d+)?$", header)
    assert match, header
    return (int(match.group(1)), int(match.group(2)) if match.group(2) else None)


@contextlib.contextmanager
def direct_only():
    """Force a single direct route regardless of the test machine's proxy configuration."""
    with patch.object(update, "proxy_from_env", return_value=None), \
            patch.object(update, "_read_wininet", return_value=(False, None)):
        yield


class FakeResponse:
    """A :class:`update._StreamResponse` stand-in driven by a scripted byte stream."""

    def __init__(self, status: int, *, body: bytes = b"", total: int | None = None,
                 range_start: int | None = None, url: str = URL,
                 on_read=None, chunk_size: int = update.READ_CHUNK) -> None:
        self.status = status
        self.url = url
        self.closed = False
        self._data = body
        self._pos = 0
        self._on_read = on_read
        self._chunk = chunk_size
        headers: dict[str, str] = {}
        if total is not None:
            headers["Content-Length"] = str(total)
        if status == 206 and range_start is not None and total is not None:
            headers["Content-Range"] = f"bytes {range_start}-{total - 1}/{total}"
        self.headers = headers

    def header(self, name: str, default=None):
        return self.headers.get(name, default)

    @property
    def length(self):
        value = self.headers.get("Content-Length")
        return int(value) if value is not None else None

    def total(self):
        return self.length

    def range_start(self):
        value = self.headers.get("Content-Range")
        if not value:
            return None
        match = re.match(r"bytes\s+(\d+)-", value)
        return int(match.group(1)) if match else None

    def read(self, amount: int = update.READ_CHUNK) -> bytes:
        if self._on_read is not None:
            self._on_read()
        size = min(amount, self._chunk)
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class FakeTransport:
    """Replays ``script`` (responses, exceptions, or callables); repeats the last entry."""

    def __init__(self, script) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        item = self.script.pop(0) if len(self.script) > 1 else (self.script[0] if self.script else None)
        if item is None:
            raise AssertionError("transport called more times than scripted")
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(kwargs)
        return item

    @property
    def routes(self):
        return [call.get("proxy") for call in self.calls]


class BaseDownloadTest(unittest.TestCase):
    def run_download(self, *, dest=None, transport, directory=None, expect="ok",
                     use_direct_only=True, **kwargs):
        scratch = Path(directory) if directory is not None else Path(tempfile.mkdtemp())
        destination = Path(dest) if dest is not None else scratch / "out.bin"
        kwargs.setdefault("sleep", lambda _s: None)
        kwargs.setdefault("connect_attempts", 2)
        kwargs.setdefault("max_attempts", 6)
        routes = direct_only() if use_direct_only else contextlib.nullcontext()
        try:
            with routes:
                update.download(URL, destination, transport=transport, **kwargs)
            return destination.read_bytes() if destination.exists() else None, transport, destination
        except BaseException as exc:  # noqa: BLE001 - re-surfaced to the test
            self.assertEqual(expect, "err", f"unexpected success: {exc}")
            return exc, transport, destination


class ResumeTests(BaseDownloadTest):
    def test_resumes_a_partial_file_with_range(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "out.bin"
            destination.write_bytes(b"A" * 40)
            transport = FakeTransport([FakeResponse(206, body=b"B" * 60, total=100, range_start=40)])
            payload, transport, destination = self.run_download(
                transport=transport, dest=destination)
            self.assertEqual(payload, b"A" * 40 + b"B" * 60)
            self.assertEqual(parse_range(transport.calls[0]["headers"].get("Range")), (40, None))

    def test_restarts_from_zero_when_server_ignores_range(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "out.bin"
            destination.write_bytes(b"X" * 40)
            transport = FakeTransport([FakeResponse(200, body=b"C" * 100, total=100)])
            payload, _, destination = self.run_download(transport=transport, dest=destination)
            self.assertEqual(payload, b"C" * 100)


class RetryTests(BaseDownloadTest):
    def test_short_read_then_resume_to_success(self) -> None:
        transport = FakeTransport([
            FakeResponse(200, body=b"D" * 40, total=100),
            FakeResponse(206, body=b"D" * 60, total=100, range_start=40),
        ])
        payload, transport, _ = self.run_download(transport=transport)
        self.assertEqual(payload, b"D" * 100)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(parse_range(transport.calls[1]["headers"].get("Range"))[0], 40)

    def test_transfer_error_then_success(self) -> None:
        transport = FakeTransport([
            update.UpdateTransferError("stalled"),
            FakeResponse(200, body=b"E" * 50, total=50),
        ])
        payload, transport, _ = self.run_download(transport=transport)
        self.assertEqual(payload, b"E" * 50)
        self.assertEqual(len(transport.calls), 2)

    def test_exhausted_budget_raises(self) -> None:
        transport = FakeTransport([update.UpdateTransferError("stalled")] * 12)
        exc, _, _ = self.run_download(transport=transport, expect="err", max_attempts=3)
        self.assertIsInstance(exc, update.UpdateDownloadError)


class FallbackRouteTests(BaseDownloadTest):
    def test_direct_connect_failure_falls_back_to_the_system_proxy(self) -> None:
        proxy = proxy_util.ProxyEndpoint("http", "127.0.0.1", 7897)

        def dispatch(kwargs):
            if kwargs["proxy"] is None:
                raise update.UpdateConnectError("no connect direct")
            return FakeResponse(200, body=b"F" * 30, total=30)

        transport = FakeTransport([dispatch, dispatch])
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, "127.0.0.1:7897")):
            self.assertEqual(update.routes_for(URL, ""), [None, proxy])
            payload, transport, _ = BaseDownloadTest.run_download(
                self, transport=transport, use_direct_only=False)
        self.assertEqual(payload, b"F" * 30)
        self.assertEqual(transport.routes, [None, None, proxy])

    def test_explicit_proxy_falls_back_to_direct(self) -> None:
        proxy = proxy_util.ProxyEndpoint("http", "proxy.local", 3128)

        def dispatch(kwargs):
            if kwargs["proxy"] is not None:
                raise update.UpdateConnectError("proxy down")
            return FakeResponse(200, body=b"G" * 12, total=12)

        transport = FakeTransport([dispatch, dispatch])
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, None)):
            self.assertEqual(update.routes_for(URL, "http://proxy.local:3128"), [proxy, None])
            payload, _, _ = BaseDownloadTest.run_download(
                self, transport=transport, proxy_setting="http://proxy.local:3128",
                use_direct_only=False)
        self.assertEqual(payload, b"G" * 12)

    def test_never_connecting_route_stops_at_the_connect_cap(self) -> None:
        transport = FakeTransport([update.UpdateConnectError("nope")] * 4)
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, "127.0.0.1:8888")):
            exc, transport, _ = BaseDownloadTest.run_download(
                self, transport=transport, expect="err", connect_attempts=2,
                use_direct_only=False)
        self.assertIsInstance(exc, update.UpdateConnectError)
        self.assertEqual(len(transport.calls), 4)
        self.assertEqual(transport.routes, [None, None,
                                            proxy_util.ProxyEndpoint("http", "127.0.0.1", 8888),
                                            proxy_util.ProxyEndpoint("http", "127.0.0.1", 8888)])


class ProxyResolutionTests(unittest.TestCase):
    explicit = proxy_util.ProxyEndpoint("http", "explicit", 1000)
    env_expected = proxy_util.ProxyEndpoint("http", "envhost", 2000)
    win = proxy_util.ProxyEndpoint("http", "winhost", 3000)

    def test_explicit_beats_everything(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=ProxyConfig("envhost", 2000)), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertEqual(update.resolve_proxy(URL, "http://explicit:1000"), self.explicit)

    def test_env_beats_wininet_and_is_converted_from_the_engine_shape(self) -> None:
        # proxy_from_env still returns httpc.ProxyConfig; resolve_proxy must convert it.
        with patch.object(update, "proxy_from_env",
                          return_value=ProxyConfig("envhost", 2000,
                                                   auth_header="Basic dXNlcjpzcDpwYXNz")), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertEqual(update.resolve_proxy(URL, ""),
                             proxy_util.ProxyEndpoint("http", "envhost", 2000,
                                                      username="user", password="sp:pass"))

    def test_env_endpoint_passes_through(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=self.env_expected), \
                patch.object(update, "_read_wininet", return_value=(False, None)):
            self.assertEqual(update.resolve_proxy(URL, ""), self.env_expected)

    def test_wininet_used_when_enabled_and_no_env(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertEqual(update.resolve_proxy(URL, ""), self.win)

    def test_wininet_disabled_is_direct_for_primary(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, "winhost:3000")):
            self.assertIsNone(update.resolve_proxy(URL, ""))

    def test_direct_setting_never_proxies(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=self.env_expected), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertIsNone(update.resolve_proxy(URL, "direct"))
            self.assertEqual(update.routes_for(URL, "direct"), [None])

    def test_bad_setting_degrades_to_auto(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, None)):
            self.assertIsNone(update.resolve_proxy(URL, "not a url"))

    def test_wininet_per_protocol_list_uses_first_http_entry(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet",
                             return_value=(True, "http=1.1.1.1:8080;https=2.2.2.2:8443")):
            self.assertEqual(update.resolve_proxy(URL, ""),
                             proxy_util.ProxyEndpoint("http", "1.1.1.1", 8080))


class ValidateProxyTests(unittest.TestCase):
    def test_accepts_auto_direct_none_and_a_url(self) -> None:
        for value in ("", "   ", "direct", "NONE", "http://host:7897", "host:8080"):
            self.assertIsNone(update.validate_proxy_setting(value), value)

    def test_accepts_every_supported_kind(self) -> None:
        for value in ("socks5://127.0.0.1:1080", "socks4a://user@h:1080",
                      "socks5h://user:pw@h:1080", "https://proxy:8443",
                      "socks5://[::1]:1080"):
            self.assertIsNone(update.validate_proxy_setting(value), value)

    def test_rejects_whitespace_junk(self) -> None:
        self.assertIsNotNone(update.validate_proxy_setting("not a url"))

    def test_rejects_non_numeric_port(self) -> None:
        self.assertIsNotNone(update.validate_proxy_setting("http://host:port"))

    def test_rejects_unknown_scheme(self) -> None:
        reason = update.validate_proxy_setting("ftp://host:21")
        self.assertIsNotNone(reason)
        self.assertIn("scheme", reason)

    def test_error_text_never_contains_an_inline_password(self) -> None:
        # The port is where a hand-built bad spec fails; the message must not echo the URL.
        reason = update.validate_proxy_setting("socks5://u:s3cret@host:notaport")
        self.assertIsNotNone(reason)
        self.assertNotIn("s3cret", reason)


class RedactionTests(unittest.TestCase):
    def test_redact_proxy_url_drops_password(self) -> None:
        redacted = update.redact_proxy_url("http://user:s3cret@proxy.local:3128")
        self.assertNotIn("s3cret", redacted)
        self.assertIn("proxy.local", redacted)

    def test_route_label_hides_proxy_credentials(self) -> None:
        proxy = proxy_util.ProxyEndpoint("http", "proxy.local", 3128,
                                         username="super", password="s3cret")
        label = update._route_label(proxy)
        self.assertEqual(label, "http://proxy.local:3128")
        self.assertNotIn("s3cret", label)
        self.assertNotIn("super", label)
        self.assertNotIn("Basic", label)

    def test_socks_route_label_has_no_credentials(self) -> None:
        proxy = proxy_util.ProxyEndpoint("socks5", "127.0.0.1", 1080,
                                         username="jane", password="hunter2")
        self.assertEqual(update._route_label(proxy), "socks5://127.0.0.1:1080")

    def test_connect_error_message_has_no_password(self) -> None:
        proxy = proxy_util.ProxyEndpoint("http", "proxy.invalid", 9,
                                         username="super", password="s3cret")
        with self.assertRaises(update.UpdateDownloadError) as caught:
            update.transport_fetch("https://github.invalid/x", proxy=proxy, connect_timeout=0.01)
        self.assertNotIn("s3cret", str(caught.exception))
        self.assertNotIn("super", str(caught.exception))


class ProxyPasswordTests(unittest.TestCase):
    """The separate stored password field flows into the resolved endpoints."""

    def test_password_applied_when_spec_has_none(self) -> None:
        endpoint = update.resolve_proxy(URL, "socks5://u@h:1080", proxy_password="pw")
        self.assertEqual(endpoint, proxy_util.ProxyEndpoint("socks5", "h", 1080,
                                                            username="u", password="pw"))

    def test_inline_spec_password_wins_over_the_stored_field(self) -> None:
        endpoint = update.resolve_proxy(URL, "socks5://u:inline@h:1080", proxy_password="other")
        self.assertEqual(endpoint.password, "inline")

    def test_password_without_username_is_not_applied(self) -> None:
        # No username to authenticate with; attaching a bare password would be meaningless
        # (and for socks would change the handshake).
        endpoint = update.resolve_proxy(URL, "http://h:3128", proxy_password="pw")
        self.assertIsNone(endpoint.username)
        self.assertIsNone(endpoint.password)

    def test_direct_and_auto_never_see_the_password(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, None)):
            self.assertIsNone(update.resolve_proxy(URL, "direct", proxy_password="pw"))
            self.assertIsNone(update.resolve_proxy(URL, "", proxy_password="pw"))

    def test_socks_setting_gets_a_single_route_without_direct_fallback(self) -> None:
        routes = update.routes_for(URL, "socks5://u@h:1080", proxy_password="pw")
        self.assertEqual(routes, [proxy_util.ProxyEndpoint("socks5", "h", 1080,
                                                           username="u", password="pw")])

    def test_http_setting_still_falls_back_to_direct(self) -> None:
        routes = update.routes_for(URL, "http://h:3128")
        self.assertEqual(routes, [proxy_util.ProxyEndpoint("http", "h", 3128), None])

    def test_download_unprotects_a_dpapi_password(self) -> None:
        captured: dict = {}
        real_routes_for = update.routes_for

        def spy_routes(url, setting, environ, proxy_password):
            captured["proxy_password"] = proxy_password
            return real_routes_for(url, setting, environ, proxy_password)

        transport = FakeTransport([FakeResponse(200, body=b"ok", total=2)])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(update, "routes_for", spy_routes):
            update.download(URL, Path(directory) / "out.bin", transport=transport,
                            proxy_setting="socks5://u@h:1080",
                            proxy_password=secrets.protect("stored-pw"),
                            sleep=lambda _s: None)
        self.assertEqual(captured["proxy_password"], "stored-pw")

    def test_proxy_error_counts_as_a_connect_failure(self) -> None:
        self.assertTrue(update._is_connect_failure(
            proxy_util.ProxyError("socks handshake failed", kind="socks5")))

    def test_socks_only_failure_says_no_direct_was_attempted(self) -> None:
        transport = FakeTransport([update.UpdateConnectError("proxy refused")] * 4)
        with tempfile.TemporaryDirectory() as directory:
            exc, _, _ = BaseDownloadTest.run_download(
                self, transport=transport, expect="err",
                proxy_setting="socks5://u@h:1080", use_direct_only=False)
        self.assertIsInstance(exc, update.UpdateConnectError)
        self.assertIn("no direct route was attempted", str(exc))
        self.assertNotIn("u@", str(exc))


class SocksEndToEndDownloadTests(BaseDownloadTest):
    """A real socks5 handshake over a loopback proxy, against a real loopback origin.

    Nothing here touches a proxy.py internal: the mini server speaks the wire protocol, so
    the test proves update.py's transport (dial, handshake, origin-form request, body
    streaming, resume) works end to end through a SOCKS5 proxy — with and without password
    authentication.
    """

    PAYLOAD = b"S" * 5000

    def start_origin(self):
        import http.server

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(SocksEndToEndDownloadTests.PAYLOAD)))
                self.end_headers()
                self.wfile.write(SocksEndToEndDownloadTests.PAYLOAD)

            def log_message(self, *args):  # silence; nothing may print
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def start_socks5(self, username=None, password=None):
        import socket as _socket

        listen = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        listen.bind(("127.0.0.1", 0))
        listen.listen(8)
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    client, _addr = listen.accept()
                except OSError:
                    return
                threading.Thread(target=self._handle, args=(client, username, password),
                                 daemon=True).start()

        def handle(client, username, password):
            import socket as _socket_inner
            try:
                head = client.recv(256)
                if not head or head[0] != 5:
                    client.close()
                    return
                methods = head[2:2 + head[1]]
                if username and password:
                    if 2 not in methods:
                        client.close()
                        return
                    client.sendall(b"\x05\x02")
                    auth = client.recv(4096)
                    if len(auth) < 4 or auth[0] != 1:
                        client.close()
                        return
                    ulen = auth[1]
                    user = auth[2:2 + ulen].decode("utf-8", "replace")
                    plen = auth[2 + ulen]
                    pwd = auth[3 + ulen:3 + ulen + plen].decode("utf-8", "replace")
                    if user != username or pwd != password:
                        client.sendall(b"\x01\x01")
                        client.close()
                        return
                    client.sendall(b"\x01\x00")
                else:
                    if 0 not in methods:
                        client.close()
                        return
                    client.sendall(b"\x05\x00")
                req = client.recv(4096)
                if len(req) < 7 or req[1] != 1:  # only CONNECT
                    client.close()
                    return
                atyp = req[3]
                if atyp == 1:
                    host = _socket.inet_ntoa(req[4:8])
                    rest = req[8:]
                elif atyp == 3:
                    host = req[5:5 + req[4]].decode("ascii")
                    rest = req[5 + req[4]:]
                else:
                    client.close()
                    return
                port = int.from_bytes(rest[:2], "big")
                upstream = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                try:
                    upstream.connect((host, port))
                except OSError:
                    client.sendall(b"\x05\x01\x00\x01" + b"\x00" * 6)
                    client.close()
                    return
                client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 4 + b"\x00" * 2)
                self._relay(client, upstream)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    client.close()

        self._handle = handle  # bound helper kept simple for the thread above
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()

        def stopper():
            stop.set()
            with contextlib.suppress(OSError):
                listen.close()
        return listen.getsockname()[1], stopper

    @staticmethod
    def _relay(client, upstream):
        import selectors
        sel = selectors.DefaultSelector()
        sel.register(client, selectors.EVENT_READ, upstream)
        sel.register(upstream, selectors.EVENT_READ, client)
        try:
            while sel.get_map():
                for key, _mask in sel.select(timeout=10):
                    try:
                        data = key.fileobj.recv(65536)
                    except OSError:
                        data = b""
                    if not data:
                        with contextlib.suppress(KeyError):
                            sel.unregister(key.fileobj)
                            sel.unregister(key.data)
                        with contextlib.suppress(OSError):
                            key.data.close()
                        continue
                    try:
                        key.data.sendall(data)
                    except OSError:
                        return
        finally:
            sel.close()

    def test_download_through_anonymous_socks5(self) -> None:
        origin = self.start_origin()
        port, stop_proxy = self.start_socks5()
        try:
            with tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "out.bin"
                with patch.object(update, "proxy_from_env", return_value=None), \
                        patch.object(update, "_read_wininet", return_value=(False, None)):
                    update.download(f"http://127.0.0.1:{origin.server_address[1]}/file",
                                    destination,
                                    proxy_setting=f"socks5://127.0.0.1:{port}",
                                    sleep=lambda _s: None)
                self.assertEqual(destination.read_bytes(), self.PAYLOAD)
        finally:
            stop_proxy()
            origin.shutdown()
            origin.server_close()

    def test_download_through_password_authenticated_socks5(self) -> None:
        origin = self.start_origin()
        port, stop_proxy = self.start_socks5(username="amd", password="sup3r-s3cret")
        try:
            with tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "out.bin"
                with patch.object(update, "proxy_from_env", return_value=None), \
                        patch.object(update, "_read_wininet", return_value=(False, None)):
                    update.download(f"http://127.0.0.1:{origin.server_address[1]}/file",
                                    destination,
                                    proxy_setting="socks5://amd@127.0.0.1:" + str(port),
                                    proxy_password="sup3r-s3cret",
                                    sleep=lambda _s: None)
                self.assertEqual(destination.read_bytes(), self.PAYLOAD)
        finally:
            stop_proxy()
            origin.shutdown()
            origin.server_close()

    def test_wrong_password_fails_without_leaking_it(self) -> None:
        origin = self.start_origin()
        port, stop_proxy = self.start_socks5(username="amd", password="right-pw")
        try:
            with tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "out.bin"
                with patch.object(update, "proxy_from_env", return_value=None), \
                        patch.object(update, "_read_wininet", return_value=(False, None)):
                    with self.assertRaises(update.UpdateDownloadError) as caught:
                        update.download(f"http://127.0.0.1:{origin.server_address[1]}/file",
                                        destination,
                                        proxy_setting="socks5://amd@127.0.0.1:" + str(port),
                                        proxy_password="wrong-pw",
                                        connect_attempts=1, max_attempts=1,
                                        sleep=lambda _s: None)
            self.assertNotIn("wrong-pw", str(caught.exception))
            self.assertNotIn("right-pw", str(caught.exception))
        finally:
            stop_proxy()
            origin.shutdown()
            origin.server_close()


class SizeMismatchTests(BaseDownloadTest):
    def test_resume_mismatch_raises_size_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "out.bin"
            destination.write_bytes(b"A" * 10)
            transport = FakeTransport([FakeResponse(206, body=b"B" * 80, total=100, range_start=20)])
            exc, _, _ = self.run_download(transport=transport, dest=destination, expect="err")
            self.assertIsInstance(exc, update.UpdateSizeError)

    def test_final_size_checked_against_content_length(self) -> None:
        transport = FakeTransport([FakeResponse(200, body=b"", total=100)] * 8)
        exc, _, _ = self.run_download(transport=transport, expect="err", max_attempts=2)
        self.assertIsInstance(exc, update.UpdateDownloadError)


class ProgressAndCancelTests(BaseDownloadTest):
    def test_progress_reports_done_and_total(self) -> None:
        seen: list[tuple[int, int | None]] = []
        transport = FakeTransport([FakeResponse(200, body=b"Z" * 10, total=10)])
        _, _, _ = self.run_download(transport=transport,
                                    progress=lambda done, total: seen.append((done, total)))
        self.assertTrue(seen, "no progress reported")
        self.assertEqual(seen[-1], (10, 10))

    def test_cancel_event_stops_the_download(self) -> None:
        cancel = threading.Event()

        def trip():
            cancel.set()

        transport = FakeTransport([FakeResponse(200, body=b"Q" * 1000, total=1000,
                                                on_read=trip, chunk_size=10)])
        exc, _, _ = self.run_download(transport=transport, cancel=cancel, expect="err")
        self.assertIsInstance(exc, update.UpdateCancelled)

    def test_end_requests_only_the_prefix(self) -> None:
        transport = FakeTransport([FakeResponse(206, body=b"P" * 8, total=1000, range_start=0)])
        payload, transport, _ = self.run_download(transport=transport, end=8)
        self.assertEqual(payload, b"P" * 8)
        self.assertEqual(parse_range(transport.calls[0]["headers"].get("Range")), (0, 7))


class PrepareApplyTests(BaseDownloadTest):
    def test_prepare_picks_the_installed_artifact_and_downloads(self) -> None:
        release = update.Release(version="9.9.9", page_url="https://x",
                                 portable_url="https://x/portable.exe",
                                 setup_url="https://x/setup.zip")
        transport = FakeTransport([FakeResponse(200, body=b"ok", total=2, url="https://x/setup.zip")])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(update.tempfile, "gettempdir", return_value=directory), \
                patch.object(update, "is_portable", return_value=False), direct_only():
            portable, downloaded, _target = update.prepare(
                release, transport=transport, sleep=lambda _s: None)
            self.assertFalse(portable)
            self.assertEqual(downloaded.read_bytes(), b"ok")
        self.assertEqual(transport.calls[0]["url"], "https://x/setup.zip")


if __name__ == "__main__":
    unittest.main()
