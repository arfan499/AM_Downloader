"""Clipboard URL detection: the gate that stops the watcher opening a dialog for prose."""

from __future__ import annotations

import unittest

from amdownloader.util.urlutil import is_http_url


class IsHttpUrlTests(unittest.TestCase):
    def test_accepts_plain_http_and_https(self) -> None:
        self.assertTrue(is_http_url("https://example.com/file.iso"))
        self.assertTrue(is_http_url("http://example.com/a?b=1&c=2"))
        self.assertTrue(is_http_url("  https://example.com/x.bin  "))

    def test_accepts_urls_with_port_and_userinfo(self) -> None:
        self.assertTrue(is_http_url("http://example.com:8080/f"))
        self.assertTrue(is_http_url("http://user:pass@example.com/f"))

    def test_rejects_other_schemes(self) -> None:
        for text in ("ftp://example.com/f", "file:///C:/x", "magnet:?xt=urn:btih:abc",
                     "javascript:alert(1)", "smb://host/share"):
            self.assertFalse(is_http_url(text), text)

    def test_rejects_text_that_is_not_a_url(self) -> None:
        for text in ("", "   ", "hello world", "see https://example.com for details",
                     "not-a-url", "http://", "https:///path"):
            self.assertFalse(is_http_url(text), text)

    def test_rejects_non_string_input(self) -> None:
        self.assertFalse(is_http_url(None))  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
