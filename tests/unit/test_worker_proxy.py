"""Proxy plumbing for the real transfer paths: ``ConnectionWorker`` and ``planner.probe``.

These close the P0 gap where the segmented worker and the probe/planner built an
``HttpConnection`` without the proxy arguments, so an explicit proxy setting was ignored by the
bytes that actually move.  Every test here drives the *real* objects (a live ``ConnectionWorker``
writing to a real ``PartFile``; the real ``probe`` entry point) against the same hermetic fakes
used by ``tests/unit/test_httpc_proxy.py``: ``127.0.0.1:0`` sockets on daemon threads, no internet,
no long sleeps.

The fake servers / relay helpers are imported, not edited -- ``test_httpc_proxy.py`` is left
untouched.
"""

from __future__ import annotations

import tempfile
import shutil
from pathlib import Path

from amdownloader.engine.planner import DownloadPlan, probe
from amdownloader.engine.scheduler import SegmentScheduler
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.engine.worker import ConnectionWorker
from amdownloader.fs.partfile import PartFile

from tests.unit.test_httpc_proxy import (
    HOST,
    SHORT,
    _ProxyEngineBase,
    _socks5_relay,
    forward_proxy_handler,
)


def _plan(url: str, size: int, ranges_ok: bool) -> DownloadPlan:
    return DownloadPlan(size=size, ranges_ok=ranges_ok, etag=None, last_modified=None,
                        filename="file", final_url=url)


class _TempDirBase(_ProxyEngineBase):
    """Adds a throwaway directory for the part file on top of the proxy-fake harness."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp = Path(tempfile.mkdtemp(prefix="amdl-proxy-"))

    def tearDown(self) -> None:
        try:
            super().tearDown()
        finally:
            shutil.rmtree(self._tmp, ignore_errors=True)


class WorkerThroughProxyTests(_TempDirBase):
    def test_worker_uses_explicit_socks5_and_proxy_password_wins(self) -> None:
        # A real ConnectionWorker, single-stream, downloading a real origin through a fake
        # SOCKS5 relay.  The spec carries a WRONG inline password; the ``proxy_password`` setting
        # carries the right one.  Per the final decision the setting wins, so the relay must see
        # ("bob", "pw") -- which simultaneously proves the worker threads the proxy AND that the
        # separate password takes precedence.
        body = b"worker-through-socks"
        origin = self.add_origin(body=body)
        proxy = self.add_fake(_socks5_relay(want_auth=True), name="socks5-worker")

        tasks = [SegmentTask(idx=0, start=0, end=len(body) - 1)]
        scheduler = SegmentScheduler(tasks, max_workers=1, size=len(body),
                                     min_segment_bytes=1, idle_timeout=SHORT, fold_after=SHORT)
        part = PartFile(self._tmp / "out.amdl-part", len(body))
        worker = ConnectionWorker(
            worker_id=0,
            url=origin.url("/data"),
            scheduler=scheduler,
            part_file=part,
            plan=_plan(origin.url("/data"), len(body), ranges_ok=False),
            timeout=SHORT,
            single_stream=True,
            environ={},
            proxy=f"socks5://bob:wrong@{HOST}:{proxy.port}",
            proxy_password="pw",
        )
        try:
            worker.run()  # completes on its own: one task -> 200 -> complete -> all done
        finally:
            part.close()

        self.assertEqual(proxy.handshakes, 1)  # the worker's bytes went through the SOCKS relay
        self.assertEqual(proxy.creds, (b"bob", b"pw"))  # proxy_password overrode the inline spec
        self.assertEqual(worker.stats.bytes_fetched, len(body))
        self.assertEqual(part.path.read_bytes(), body)  # destination file written via the proxy
        self.assertEqual(origin.paths, ["/data"])

    def test_worker_single_connection_survives_proxy_across_reconnects(self) -> None:
        # The worker owns ONE HttpConnection for its whole life.  Force a reconnect (close the
        # socket mid-life) and confirm the SECOND transfer still goes through the proxy, i.e. the
        # resolved route survives -- the whole point of threading it at construction, not per-request.
        body = b"abcdef"
        origin = self.add_origin(body=body)
        proxy = self.add_fake(_socks5_relay(want_auth=False), name="socks5-reuse")

        tasks = [SegmentTask(idx=0, start=0, end=len(body) - 1)]
        scheduler = SegmentScheduler(tasks, max_workers=1, size=len(body),
                                     min_segment_bytes=1, idle_timeout=SHORT, fold_after=SHORT)
        part = PartFile(self._tmp / "out2.amdl-part", len(body))
        worker = ConnectionWorker(
            worker_id=0, url=origin.url("/r"), scheduler=scheduler, part_file=part,
            plan=_plan(origin.url("/r"), len(body), ranges_ok=False),
            timeout=SHORT, single_stream=True, environ={},
            proxy=f"socks5://{HOST}:{proxy.port}",
        )
        try:
            worker.run()
            self.assertEqual(proxy.handshakes, 1)
            # Simulate a dropped socket on the SAME connection instance, then transfer again.
            worker.connection.close()
            writer = part.writer(0)
            try:
                from amdownloader.engine.segmenter import SegmentTask as _ST
                retry_task = _ST(idx=1, start=0, end=len(body) - 1)
                worker._transfer(retry_task, writer)
            finally:
                writer.close()
                worker.connection.close()  # release the reused instance's second tunnel socket
        finally:
            part.close()
        # Second transfer on the reused instance re-opened a SOCKS tunnel: the proxy survived close().
        self.assertEqual(proxy.handshakes, 2)
        self.assertEqual(origin.paths, ["/r", "/r"])


class ProbeThroughProxyTests(_TempDirBase):
    def test_probe_reaches_forward_proxy_not_origin(self) -> None:
        # The probe/planner path with an explicit http forward proxy must contact the proxy.  The
        # origin host is a fake name that never resolves: reaching it would be impossible, so a
        # returned plan with the proxy's canned size proves the request went to the proxy.
        proxy = self.add_fake(forward_proxy_handler, name="forward-probe")
        plan = probe("http://origin.invalid/file", headers={}, timeout=SHORT,
                     environ={}, proxy=f"http://user:pass@{HOST}:{proxy.port}")
        self.assertGreaterEqual(proxy.connections, 1)
        head = bytes(proxy.received).decode("latin-1")
        self.assertIn("GET http://origin.invalid/file HTTP/1.1", head)  # absolute-URI forward
        self.assertIn("Proxy-Authorization: Basic ", head)
        self.assertEqual(plan.size, len(b"hello-through-proxy"))


class DirectOverridesEnvTests(_TempDirBase):
    def test_probe_direct_ignores_environment_proxy(self) -> None:
        origin = self.add_origin(body=b"direct-probe-body")
        proxy = self.add_fake(forward_proxy_handler, name="unused-probe")
        plan = probe(origin.url("/x"), timeout=SHORT,
                     environ={"http_proxy": f"http://{HOST}:{proxy.port}"}, proxy="direct")
        self.assertEqual(proxy.connections, 0)  # "direct" beats http_proxy
        self.assertEqual(plan.size, len(b"direct-probe-body"))
        self.assertIn("/x", origin.paths)

    def test_worker_direct_ignores_environment_proxy(self) -> None:
        body = b"direct-worker-body"
        origin = self.add_origin(body=body)
        proxy = self.add_fake(forward_proxy_handler, name="unused-worker")
        tasks = [SegmentTask(idx=0, start=0, end=len(body) - 1)]
        scheduler = SegmentScheduler(tasks, max_workers=1, size=len(body),
                                     min_segment_bytes=1, idle_timeout=SHORT, fold_after=SHORT)
        part = PartFile(self._tmp / "direct.amdl-part", len(body))
        worker = ConnectionWorker(
            worker_id=0, url=origin.url("/y"), scheduler=scheduler, part_file=part,
            plan=_plan(origin.url("/y"), len(body), ranges_ok=False),
            timeout=SHORT, single_stream=True,
            environ={"http_proxy": f"http://{HOST}:{proxy.port}"}, proxy="direct",
        )
        try:
            worker.run()
        finally:
            part.close()
        self.assertEqual(proxy.connections, 0)  # never contacted the environment proxy
        self.assertEqual(part.path.read_bytes(), body)
        self.assertEqual(origin.paths, ["/y"])


class EmptyProxyPreservesEnvTests(_TempDirBase):
    def test_worker_empty_proxy_still_uses_environment(self) -> None:
        # "" must remain exactly the old environment-only path: the worker resolves the proxy from
        # the injected environ, not from an explicit setting.
        proxy = self.add_fake(forward_proxy_handler, name="env-worker")
        body = b"hello-through-proxy"  # matches the forward fake's canned body
        tasks = [SegmentTask(idx=0, start=0, end=len(body) - 1)]
        scheduler = SegmentScheduler(tasks, max_workers=1, size=len(body),
                                     min_segment_bytes=1, idle_timeout=SHORT, fold_after=SHORT)
        part = PartFile(self._tmp / "env.amdl-part", len(body))
        worker = ConnectionWorker(
            worker_id=0, url="http://origin.invalid/z", scheduler=scheduler, part_file=part,
            plan=_plan("http://origin.invalid/z", len(body), ranges_ok=False),
            timeout=SHORT, single_stream=True,
            environ={"http_proxy": f"http://{HOST}:{proxy.port}"}, proxy="",
        )
        try:
            worker.run()
        finally:
            part.close()
        self.assertGreaterEqual(proxy.connections, 1)  # environment proxy honoured
        self.assertEqual(part.path.read_bytes(), body)


if __name__ == "__main__":  # pragma: no cover
    import unittest

    unittest.main()
