"""Browser hand-off API: token gate, payload validation, and a real round trip."""

from __future__ import annotations

import json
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

    def test_unknown_endpoint_is_404(self) -> None:
        request = urllib.request.Request(f"{self.api.base_url}/shutdown", data=b"{}",
                                         method="POST")
        try:
            urllib.request.urlopen(request, timeout=5)
            self.fail("should not succeed")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)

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
