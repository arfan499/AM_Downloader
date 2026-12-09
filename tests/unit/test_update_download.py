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
        proxy = ProxyConfig("127.0.0.1", 7897)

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
        proxy = ProxyConfig("proxy.local", 3128)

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
        self.assertEqual(transport.routes, [None, None, ProxyConfig("127.0.0.1", 8888),
                                             ProxyConfig("127.0.0.1", 8888)])


class ProxyResolutionTests(unittest.TestCase):
    explicit = ProxyConfig("explicit", 1000)
    env = ProxyConfig("envhost", 2000)
    win = ProxyConfig("winhost", 3000)

    def test_explicit_beats_everything(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=self.env), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertEqual(update.resolve_proxy(URL, "http://explicit:1000"), self.explicit)

    def test_env_beats_wininet(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=self.env), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertEqual(update.resolve_proxy(URL, ""), self.env)

    def test_wininet_used_when_enabled_and_no_env(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(True, "winhost:3000")):
            self.assertEqual(update.resolve_proxy(URL, ""), self.win)

    def test_wininet_disabled_is_direct_for_primary(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=None), \
                patch.object(update, "_read_wininet", return_value=(False, "winhost:3000")):
            self.assertIsNone(update.resolve_proxy(URL, ""))

    def test_direct_setting_never_proxies(self) -> None:
        with patch.object(update, "proxy_from_env", return_value=self.env), \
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
            self.assertEqual(update.resolve_proxy(URL, ""), ProxyConfig("1.1.1.1", 8080))


class ValidateProxyTests(unittest.TestCase):
    def test_accepts_auto_direct_none_and_a_url(self) -> None:
        for value in ("", "   ", "direct", "NONE", "http://host:7897", "host:8080"):
            self.assertIsNone(update.validate_proxy_setting(value), value)

    def test_rejects_whitespace_junk(self) -> None:
        self.assertIsNotNone(update.validate_proxy_setting("not a url"))

    def test_rejects_non_numeric_port(self) -> None:
        self.assertIsNotNone(update.validate_proxy_setting("http://host:port"))


class RedactionTests(unittest.TestCase):
    def test_redact_proxy_url_drops_password(self) -> None:
        redacted = update.redact_proxy_url("http://user:s3cret@proxy.local:3128")
        self.assertNotIn("s3cret", redacted)
        self.assertIn("proxy.local", redacted)

    def test_route_label_hides_proxy_password(self) -> None:
        proxy = ProxyConfig("proxy.local", 3128, auth_header="Basic c3VwZXI6czNjcmV0")
        label = update._route_label(proxy)
        self.assertNotIn("s3cret", label)
        self.assertNotIn("Basic", label)
        self.assertIn("proxy.local:3128", label)

    def test_connect_error_message_has_no_password(self) -> None:
        proxy = ProxyConfig("proxy.local", 9, auth_header="Basic c3VwZXI6czNjcmV0")
        with self.assertRaises(update.UpdateDownloadError) as caught:
            update.transport_fetch("https://github.invalid/x", proxy=proxy, connect_timeout=0.01)
        self.assertNotIn("s3cret", str(caught.exception))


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
