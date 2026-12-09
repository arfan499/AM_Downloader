"""HTTP request building, proxy selection and validator/credential handling."""

from __future__ import annotations

import base64
import http.server
import threading
import unittest
from unittest.mock import patch

from amdownloader.engine.httpc import (
    HttpConnection,
    ProxyConfig,
    basic_auth_header,
    build_headers,
    proxy_from_env,
    range_header,
)
from amdownloader.engine.httpc import Response, _ClosingHTTPConnection
from amdownloader.util.urlutil import host_key, resolve_redirect, split_url, strip_credentials


class HeaderTests(unittest.TestCase):
    def test_socket_closed_when_connect_setup_fails(self) -> None:
        class TrackedSocket:
            closed = False

            def settimeout(self, _timeout: float) -> None:
                pass

            def setsockopt(self, *_args: object) -> None:
                raise OSError("setup failed")

            def close(self) -> None:
                self.closed = True

        tracked = TrackedSocket()
        conn = _ClosingHTTPConnection("example.test")
        with patch.object(conn, "_create_connection", return_value=tracked):
            with self.assertRaisesRegex(OSError, "setup failed"):
                conn.connect()
        self.assertTrue(tracked.closed)
        self.assertIsNone(conn.sock)

    def test_setup_error_survives_socket_close_error(self) -> None:
        class TrackedSocket:
            closed = False

            def settimeout(self, _timeout: float) -> None:
                pass

            def setsockopt(self, *_args: object) -> None:
                raise OSError("setup failed")

            def close(self) -> None:
                self.closed = True
                raise RuntimeError("close failed")

        tracked = TrackedSocket()
        conn = _ClosingHTTPConnection("example.test")
        with patch.object(conn, "_create_connection", return_value=tracked):
            with self.assertRaisesRegex(OSError, "setup failed"):
                conn.connect()
        self.assertTrue(tracked.closed)
        self.assertIsNone(conn.sock)

    def test_request_setup_failure_closes_socket_and_translates_error(self) -> None:
        class TrackedSocket:
            closed = False

            def settimeout(self, _timeout: float) -> None:
                pass

            def setsockopt(self, *_args: object) -> None:
                raise OSError("setup failed")

            def close(self) -> None:
                self.closed = True

        tracked = TrackedSocket()
        client = HttpConnection(environ={})
        with patch("http.client.socket.create_connection", return_value=tracked):
            with self.assertRaisesRegex(Exception, "GET http://example.test/ failed"):
                client.request("GET", "http://example.test/")
        self.assertTrue(tracked.closed)
        self.assertIsNone(client._conn)

    def test_real_http_request_socket_lifecycle(self) -> None:
        accepted: list[object] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self) -> tuple[object, object]:
                request, address = super().get_request()
                accepted.append(request)
                return request, address

        server = Server(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        client = HttpConnection(environ={})
        try:
            response = client.request("GET", f"http://127.0.0.1:{server.server_port}/")
            self.assertEqual(response.read(), b"ok")
            self.assertEqual(len(accepted), 1)
            connection = client._conn
            self.assertIsNotNone(connection)
            sock = connection.sock  # type: ignore[union-attr]
            self.assertIsNotNone(sock)
            self.assertFalse(sock._closed)

            # Closing the HTTPConnection after a successful production-path request closes
            # its actual socket; no mocked connection/request methods are involved.
            client.close()
            self.assertTrue(sock._closed)
            self.assertIsNone(client._conn)
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_socket_closed_when_response_setup_fails(self) -> None:
        class TrackedSocket:
            closed = False

            def settimeout(self, _timeout: float) -> None:
                pass

            def setsockopt(self, *_args: object) -> None:
                pass

            def close(self) -> None:
                self.closed = True

        tracked = TrackedSocket()
        conn = _ClosingHTTPConnection("example.test")
        conn.sock = tracked  # type: ignore[assignment]
        client = HttpConnection(environ={})
        with patch.object(conn, "request", side_effect=OSError("request failed")), \
             patch.object(client, "_open", return_value=conn):
            with self.assertRaisesRegex(Exception, "GET http://example.test/ failed"):
                client.request("GET", "http://example.test/")
        self.assertTrue(tracked.closed)
        self.assertIsNone(conn.sock)
        self.assertIsNone(client._conn)  # type: ignore[attr-defined]

    def test_successful_response_and_connection_close_socket_lifecycle(self) -> None:
        class TrackedSocket:
            closed = False

            def close(self) -> None:
                self.closed = True

        class RawResponse:
            status = 200
            reason = "OK"
            headers = {}
            will_close = False
            closed = False

            def read(self, _amount: int = 65536) -> bytes:
                return b"body"

            def close(self) -> None:
                self.closed = True

        tracked = TrackedSocket()
        raw = RawResponse()
        response = Response(raw, "http://example.test/")  # type: ignore[arg-type]
        conn = _ClosingHTTPConnection("example.test")
        conn.sock = tracked  # type: ignore[assignment]

        self.assertEqual(response.read(), b"body")
        response.close()
        self.assertTrue(raw.closed, "closing the response must close its raw response")
        self.assertFalse(tracked.closed, "response close alone must not prematurely close keep-alive socket")

        conn.close()
        self.assertTrue(tracked.closed, "closing the connection must close its socket")
        self.assertIsNone(conn.sock)

    def test_identity_encoding_is_forced(self) -> None:
        headers = build_headers({"Accept-Encoding": "gzip, br"})
        self.assertEqual(headers["Accept-Encoding"], "identity")
        self.assertIn("User-Agent", headers)

    def test_auth_header_added_once(self) -> None:
        headers = build_headers(None, ("user", "pass"))
        self.assertEqual(headers["Authorization"], basic_auth_header("user", "pass"))
        explicit = build_headers({"Authorization": "Bearer token"}, ("user", "pass"))
        self.assertEqual(explicit["Authorization"], "Bearer token")

    def test_basic_auth_header(self) -> None:
        expected = "Basic " + base64.b64encode(b"user:pass").decode("ascii")
        self.assertEqual(basic_auth_header("user", "pass"), expected)

    def test_range_header(self) -> None:
        self.assertEqual(range_header(0, 0), "bytes=0-0")
        self.assertEqual(range_header(10, 19), "bytes=10-19")
        with self.assertRaises(ValueError):
            range_header(-1, 10)
        with self.assertRaises(ValueError):
            range_header(10, 9)


class ProxyTests(unittest.TestCase):
    def test_parses_host_port_and_credentials(self) -> None:
        proxy = proxy_from_env("http://example.com/x",
                               {"http_proxy": "http://user:p%40ss@proxy.local:3128"})
        assert proxy is not None
        self.assertEqual(proxy.host, "proxy.local")
        self.assertEqual(proxy.port, 3128)
        self.assertEqual(proxy.auth_header, basic_auth_header("user", "p@ss"))

    def test_default_port(self) -> None:
        proxy = proxy_from_env("https://example.com/x",
                               {"HTTPS_PROXY": "proxy.local"})
        assert proxy is not None
        self.assertEqual(proxy.port, 8080)

    def test_no_proxy_wildcard_and_suffix(self) -> None:
        self.assertIsNone(proxy_from_env(
            "http://example.com/x",
            {"http_proxy": "http://proxy:1", "no_proxy": "*"}))
        self.assertIsNone(proxy_from_env(
            "http://api.example.com/x",
            {"http_proxy": "http://proxy:1", "no_proxy": "example.com"}))
        self.assertIsNotNone(proxy_from_env(
            "http://example.com/x",
            {"http_proxy": "http://proxy:1", "no_proxy": "example.com:9999"}))
        self.assertIsNone(proxy_from_env(
            "http://example.com/x",
            {"http_proxy": "http://proxy:1", "no_proxy": "example.com:80"}))

    def test_all_proxy_fallback(self) -> None:
        proxy = proxy_from_env("http://example.com/x", {"ALL_PROXY": "http://proxy:9"})
        assert proxy is not None
        self.assertEqual(proxy.port, 9)

    def test_proxy_authorization(self) -> None:
        self.assertEqual(ProxyConfig("h", 1).authorization(), {})
        self.assertEqual(ProxyConfig("h", 1, "Basic x").authorization(),
                         {"Proxy-Authorization": "Basic x"})


class UrlUtilTests(unittest.TestCase):
    def test_split_url_defaults(self) -> None:
        parts = split_url("https://Example.COM/a/b?q=1")
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.host, "example.com")
        self.assertEqual(parts.port, 443)
        self.assertEqual(parts.request_target, "/a/b?q=1")
        self.assertEqual(host_key("http://h:8080/x"), ("http", "h", 8080))

    def test_split_url_rejects_bad_input(self) -> None:
        for bad in ("ftp://h/x", "file:///c:/x", "http:///x", "https://h:99999/x"):
            with self.assertRaises(ValueError, msg=bad):
                split_url(bad)

    def test_resolve_redirect(self) -> None:
        self.assertEqual(resolve_redirect("http://a/x/y", "/b"),
                         "http://a/b")
        self.assertEqual(resolve_redirect("http://a/x/y", "https://b:8443/z?q=1"),
                         "https://b:8443/z?q=1")
        with self.assertRaises(ValueError):
            resolve_redirect("http://a/x", "ftp://b/x")

    def test_strip_credentials(self) -> None:
        self.assertEqual(strip_credentials("http://user:pass@h/p?q=1"), "http://h/p?q=1")
        self.assertEqual(strip_credentials("http://h/p"), "http://h/p")

    def test_connection_origin_switch_is_transparent(self) -> None:
        # No network: just prove the object tracks no state until a request is made.
        connection = HttpConnection(environ={})
        self.assertIsNone(connection._conn)  # type: ignore[attr-defined]
        connection.close()
        connection.close()


if __name__ == "__main__":
    unittest.main()
