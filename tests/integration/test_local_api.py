"""Browser hand-off API: token gate, payload validation, and a real round trip."""

from __future__ import annotations

import json
import socket
import time
import unittest
import urllib.error
import urllib.request

from amdownloader.app.local_api import TOKEN_HEADER, LocalApi, new_token


class LocalApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.added: list[tuple[str, str | None, str | None]] = []
        self.token = new_token()
        self.api = LocalApi(self.token, on_add=self._record, port=0)
        self.assertTrue(self.api.start(), self.api.last_error)
        self.addCleanup(self.api.stop)

    def _record(self, url: str, filename: str | None, folder: str | None,
                referer: str | None = None) -> None:
        self.added.append((url, filename, folder, referer))

    # -- helpers -----------------------------------------------------------

    def get(self, path: str) -> tuple[int, dict]:
        with urllib.request.urlopen(f"{self.api.base_url}{path}", timeout=5) as r:
            return r.status, json.loads(r.read().decode())

    def post(self, payload: dict, token: str | None) -> tuple[int, dict]:
        data = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[TOKEN_HEADER] = token
        request = urllib.request.Request(f"{self.api.base_url}/add", data=data,
                                         headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    # -- tests -------------------------------------------------------------

    def test_ping_identifies_the_app_without_a_token(self) -> None:
        status, body = self.get("/ping")
        self.assertEqual(status, 200)
        self.assertEqual(body["app"], "AM Downloader")
        self.assertIn("version", body)

    def test_ping_is_the_only_unauthenticated_endpoint(self) -> None:
        status, body = self.post({"url": "https://example.com/f.bin"}, token=None)
        self.assertEqual(status, 401)
        self.assertFalse(body["ok"])
        self.assertEqual(self.added, [])

    def test_wrong_token_is_rejected(self) -> None:
        status, _ = self.post({"url": "https://example.com/f.bin"}, token="nope")
        self.assertEqual(status, 401)
        self.assertEqual(self.added, [])

    def test_valid_token_queues_the_download(self) -> None:
        status, body = self.post(
            {"url": "https://example.com/f.bin", "filename": "f.bin"}, token=self.token)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(self.added, [("https://example.com/f.bin", "f.bin", None, None)])

    def test_missing_url_is_a_client_error_not_a_crash(self) -> None:
        status, body = self.post({"filename": "x"}, token=self.token)
        self.assertEqual(status, 400)
        self.assertIn("url", body["error"])
        self.assertEqual(self.added, [])

    def test_unknown_endpoint_small_body_is_stable_404(self) -> None:
        for _ in range(20):
            response = self._raw_post(b"Content-Length: 2\r\n", b"{}")
            self.assertEqual(response[0], 404)
            self.assertEqual(response[1].get("connection"), "close")
            self.assertEqual(json.loads(response[2]), {"ok": False, "error": "unknown endpoint"})
            self.assertEqual(self.get("/ping")[0], 200)

    def _raw_post(self, headers: bytes, body: bytes = b"", *, send_body: bool = True,
                  path: str = "/unknown") -> tuple[int, dict[str, str], bytes]:
        with socket.create_connection((self.api.host, self.api.port), timeout=4) as sock:
            sock.settimeout(4)
            sock.sendall(f"POST {path} HTTP/1.1\r\nHost: localhost\r\n".encode() + headers + b"\r\n" + (body if send_body else b""))
            data = bytearray()
            while True:
                try:
                    chunk = sock.recv(4096)
                except (ConnectionResetError, OSError):
                    if data:
                        break
                    raise
                if not chunk:
                    break
                data.extend(chunk)
            raw = bytes(data)
        if not raw:
            return 0, {}, b""
        head, payload = raw.split(b"\r\n\r\n", 1)
        lines = head.decode("ascii").split("\r\n")
        status = int(lines[0].split()[1])
        parsed = {k.strip().lower(): v.strip() for line in lines[1:] for k, _, v in [line.partition(":")]}
        self.assertEqual(int(parsed["content-length"]), len(payload))
        return status, parsed, payload

    def test_unknown_post_oversized_length_closes_and_ping_survives(self) -> None:
        response = self._raw_post(b"Content-Length: 65537\r\n", send_body=False)
        self.assertEqual(response[0], 404)
        self.assertEqual(response[1].get("connection"), "close")
        self.assertEqual(json.loads(response[2])["error"], "unknown endpoint")
        self.assertEqual(self.get("/ping")[0], 200)

    def test_huge_decimal_content_length_closes_without_conversion(self) -> None:
        response = self._raw_post(b"Content-Length: " + b"9" * 5000 + b"\r\n", send_body=False)
        self.assertEqual(response[0], 404)
        self.assertEqual(response[1].get("connection"), "close")
        self.assertEqual(json.loads(response[2])["error"], "unknown endpoint")
        self.assertEqual(self.get("/ping")[0], 200)

    def test_add_oversized_length_closes_without_draining_or_callback(self) -> None:
        response = self._raw_post(b"Content-Length: 65537\r\n", send_body=False, path="/add")
        self.assertEqual(response[0], 400)
        self.assertEqual(response[1].get("connection"), "close")
        self.assertEqual(json.loads(response[2]), {"ok": False, "error": "body missing or too large"})
        self.assertEqual(self.added, [])
        self.assertEqual(self.get("/ping")[0], 200)

    def test_unknown_post_incomplete_body_times_out_and_ping_survives(self) -> None:
        self.assertEqual(self._raw_post(b"Content-Length: 2\r\n", b"x"), (0, {}, b""))
        self.assertEqual(self.get("/ping")[0], 200)

    def test_post_slow_trickle_exceeds_total_deadline_and_ping_survives(self) -> None:
        started = time.monotonic()
        with socket.create_connection((self.api.host, self.api.port), timeout=4) as sock:
            sock.settimeout(4)
            body = json.dumps({"url": "https://example.com/trickle"}).encode()
            sock.sendall(
                b"POST /add HTTP/1.1\r\nHost: localhost\r\n"
                + f"Content-Length: {len(body)}\r\n{TOKEN_HEADER}: {self.token}\r\n\r\n".encode()
                + body[:1]
            )
            ended = False
            for _ in range(6):
                time.sleep(0.45)
                try:
                    sock.sendall(body[1:2])
                except OSError:
                    ended = True
                    break
            if not ended:
                try:
                    response = sock.recv(4096)
                except (ConnectionResetError, OSError):
                    ended = True
                else:
                    ended = not response
                    self.assertFalse(response, f"unexpected response: {response!r}")
            self.assertTrue(ended, "server did not close the slow-trickle connection")
            self.assertLess(time.monotonic() - started, 3.5)
        self.assertEqual(self.added, [])
        self.assertEqual(self.get("/ping")[0], 200)

    def test_unknown_post_chunked_closes_without_drain(self) -> None:
        self.assertEqual(self._raw_post(b"Transfer-Encoding: chunked\r\n"), (0, {}, b""))
        self.assertEqual(self.get("/ping")[0], 200)

    def test_unknown_post_framing_rejections_close_without_response(self) -> None:
        cases = [
            b"Content-Length: nope\r\n", b"Content-Length: -1\r\n",
            b"Content-Length: +1\r\n", b"Content-Length: 1\r\nContent-Length: 1\r\n",
            b"Content-Length: 1, 1\r\n", b"Transfer-Encoding: chunked\r\n",
            b"Transfer-Encoding: chunked\r\nContent-Length: 0\r\n",
        ]
        for headers in cases:
            with self.subTest(headers=headers):
                self.assertEqual(self._raw_post(headers), (0, {}, b""))
                self.assertEqual(self.get("/ping")[0], 200)

    def test_unknown_post_missing_and_zero_length_are_404(self) -> None:
        for headers in (b"", b"Content-Length: 0\r\n"):
            with self.subTest(headers=headers):
                status, parsed, body = self._raw_post(headers)
                self.assertEqual(status, 404)
                self.assertEqual(parsed.get("connection"), "close")
                self.assertEqual(json.loads(body)["error"], "unknown endpoint")
                self.assertEqual(self.get("/ping")[0], 200)

    def test_handler_error_is_reported_not_raised(self) -> None:
        def explode(url: str, filename: str | None, folder: str | None,
                    referer: str | None = None) -> None:
            raise ValueError("nope")

        api = LocalApi(self.token, on_add=explode, port=0)
        self.assertTrue(api.start(), api.last_error)
        self.addCleanup(api.stop)
        data = json.dumps({"url": "https://example.com/x"}).encode()
        request = urllib.request.Request(
            f"{api.base_url}/add", data=data,
            headers={TOKEN_HEADER: self.token, "Content-Type": "application/json"},
            method="POST")
        try:
            urllib.request.urlopen(request, timeout=5)
            self.fail("should not succeed")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            self.assertIn("nope", json.loads(exc.read().decode())["error"])


    def test_referer_is_forwarded_to_the_callback(self) -> None:
        status, body = self.post(
            {"url": "https://example.com/f.bin", "referer": "https://example.com/page"},
            token=self.token)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(self.added[0][3], "https://example.com/page")


if __name__ == "__main__":
    unittest.main()
