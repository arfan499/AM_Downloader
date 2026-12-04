"""End-to-end engine runs against the local controllable server."""

from __future__ import annotations

import unittest
from pathlib import Path

from amdownloader.engine.planner import DownloadPlan
from tests.support import (
    RecordingProgressStore,
    ServerTestCase,
    run_engine,
    sha256_bytes,
    sha256_file,
)


class DownloadEngineTests(ServerTestCase):
    def test_parallel_download_is_byte_exact(self) -> None:
        size = 1024 * 1024
        server = self.serve(size=size, seed=7)
        dest = self.tmp / "out.bin"
        store = RecordingProgressStore()

        result = run_engine(server.url("/file.bin"), dest, conns=4,
                            min_segment_bytes=1, progress_store=store)

        self.assertTrue(result.complete)
        self.assertEqual(result.size, size)
        self.assertEqual(sha256_file(dest), sha256_bytes(server.payload))
        self.assertEqual(dest.read_bytes(), server.payload)
        self.assertFalse(Path(str(dest) + ".amdl-part").exists())
        # Regression: fetched_bytes used to read the worker list after it was cleared,
        # so it always reported 0 even for a completed download.
        self.assertGreaterEqual(result.fetched_bytes, size)
        self.assertLessEqual(result.fetched_bytes, size + 1024 * 1024)

        rows = store.last_snapshot()
        self.assertTrue(rows)
        covered = sum(end - start + 1 for _, start, end, _, _ in rows)
        self.assertEqual(covered, size)
        self.assertTrue(all(done for _, _, _, _, done in rows))

    def test_single_stream_when_ranges_are_unsupported(self) -> None:
        size = 512 * 1024
        server = self.serve(size=size, seed=8, no_ranges=True)
        dest = self.tmp / "single.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=4)

        self.assertTrue(result.complete)
        self.assertEqual(dest.read_bytes(), server.payload)
        self.assertGreaterEqual(server.status_counts.get(200, 0), 1)
        self.assertNotIn(206, server.status_counts)

    def test_empty_file_download(self) -> None:
        server = self.serve(size=0)
        dest = self.tmp / "empty.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=4)

        self.assertTrue(result.complete)
        self.assertEqual(result.size, 0)
        self.assertTrue(dest.exists())
        self.assertEqual(dest.stat().st_size, 0)
        self.assertEqual(result.sha256, sha256_bytes(b""))

    def test_unknown_length_uses_the_append_path(self) -> None:
        size = 256 * 1024
        server = self.serve(size=size, seed=9)
        plan = DownloadPlan(
            size=None,
            ranges_ok=False,
            etag=None,
            last_modified=None,
            filename="file.bin",
            final_url=server.url("/file.bin"),
        )
        dest = self.tmp / "append.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=1, plan=plan)

        self.assertTrue(result.complete)
        self.assertEqual(result.size, size)
        self.assertEqual(dest.read_bytes(), server.payload)

    def test_range_ignored_recovery_falls_back_to_one_stream(self) -> None:
        size = 512 * 1024
        server = self.serve(size=size, seed=10, ignore_range=True, etag=None)
        # Force the engine to start in parallel mode; the first worker request gets 200
        # without a validator and must degrade to a single stream instead of writing at
        # invalid offsets.
        plan = DownloadPlan(
            size=size,
            ranges_ok=True,
            etag=None,
            last_modified=None,
            filename="file.bin",
            final_url=server.url("/file.bin"),
        )
        dest = self.tmp / "ignored.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=2, plan=plan,
                            min_segment_bytes=1)

        self.assertTrue(result.complete)
        self.assertEqual(result.restarts, 1)
        self.assertEqual(dest.read_bytes(), server.payload)

    def test_429_on_the_probe_is_retried_not_fatal(self) -> None:        # Regression: a host that throttles the very first request used to kill the download
        # outright, because probe() had no retry and RateLimited escaped to the caller.
        size = 256 * 1024
        server = self.serve(size=size, seed=3, fail_429_count=1)
        dest = self.tmp / "probe-limited.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=1)

        self.assertTrue(result.complete)
        self.assertEqual(dest.read_bytes(), server.payload)
        self.assertGreaterEqual(server.status_counts.get(429, 0), 1)

    def test_429_dials_down_and_still_completes(self) -> None:
        size = 4 * 1024 * 1024
        # Deterministic: the server answers the first two *ranged* requests with 429 regardless
        # of timing, so the test never depends on two sockets happening to overlap. The probe
        # (HEAD) is unaffected, so the download starts normally and the workers hit the limit.
        server = self.serve(size=size, seed=11, fail_429_ranges=2)
        dest = self.tmp / "limited.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=2,
                            min_segment_bytes=1)

        self.assertTrue(result.complete)
        self.assertEqual(dest.read_bytes(), server.payload)
        self.assertGreaterEqual(server.status_counts.get(429, 0), 1)
        self.assertGreaterEqual(result.dial_downs, 1)


if __name__ == "__main__":
    unittest.main()
