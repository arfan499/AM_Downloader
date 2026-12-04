"""unittest suite for the AM Downloader Range spike (stdlib only, no pytest).

Covers server contract (206 slice, 416 out of range, HEAD, 400 on unsupported forms), the segment
plan arithmetic (balanced, gap-free, overlap-free, last segment clamped) and end-to-end
reconstruction of a file over many connections, including against a deliberately throttled server.

Run from the repository root:  python -m unittest discover -s spike -v
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest

import bench
import range_server

PAYLOAD = range_server.generate_file(200_000, seed=7)   # 200 kB, not a power of two
SMALL = range_server.generate_file(37_123, seed=11)     # awkward size for segmentation
PATH = "/file.bin"


class RangeServerContractTests(unittest.TestCase):
    def test_head_advertises_length_and_accept_ranges(self) -> None:
        with range_server.start_server(payload=PAYLOAD) as server:
            status, headers, body = bench.request(server.base_url, PATH, method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["content-length"]), len(PAYLOAD))
        self.assertEqual(headers["accept-ranges"].lower(), "bytes")
        self.assertEqual(body, b"")

    def test_full_get_returns_whole_file(self) -> None:
        with range_server.start_server(payload=PAYLOAD) as server:
            status, headers, body = bench.request(server.base_url, PATH)
        self.assertEqual(status, 200)
        self.assertEqual(headers["accept-ranges"].lower(), "bytes")
        self.assertEqual(len(body), len(PAYLOAD))
        self.assertEqual(body, PAYLOAD)

    def test_range_request_returns_206_with_exact_slice(self) -> None:
        start, end = 1000, 1999
        with range_server.start_server(payload=PAYLOAD) as server:
            status, headers, body = bench.request(
                server.base_url, PATH, headers={"Range": f"bytes={start}-{end}"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["content-range"], f"bytes {start}-{end}/{len(PAYLOAD)}")
        self.assertEqual(headers["accept-ranges"].lower(), "bytes")
        self.assertEqual(int(headers["content-length"]), end - start + 1)
        self.assertEqual(body, PAYLOAD[start:end + 1])

    def test_open_ended_and_suffix_ranges(self) -> None:
        with range_server.start_server(payload=PAYLOAD) as server:
            status, headers, body = bench.request(
                server.base_url, PATH, headers={"Range": "bytes=199990-"})
            self.assertEqual(status, 206)
            self.assertEqual(body, PAYLOAD[199990:])
            self.assertEqual(headers["content-range"],
                             f"bytes 199990-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")

            status, headers, body = bench.request(
                server.base_url, PATH, headers={"Range": "bytes=-500"})
            self.assertEqual(status, 206)
            self.assertEqual(body, PAYLOAD[-500:])
            self.assertEqual(headers["content-range"],
                             f"bytes {len(PAYLOAD) - 500}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")

    def test_range_end_beyond_eof_is_clamped_not_rejected(self) -> None:
        start = 199_990
        with range_server.start_server(payload=PAYLOAD) as server:
            status, headers, body = bench.request(
                server.base_url, PATH, headers={"Range": f"bytes={start}-{len(PAYLOAD) + 5000}"})
        self.assertEqual(status, 206)
        self.assertEqual(headers["content-range"],
                         f"bytes {start}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}")
        self.assertEqual(body, PAYLOAD[start:])

    def test_out_of_range_returns_416(self) -> None:
        size = len(PAYLOAD)
        with range_server.start_server(payload=PAYLOAD) as server:
            status, headers, _ = bench.request(
                server.base_url, PATH, headers={"Range": f"bytes={size}-{size + 99}"})
        self.assertEqual(status, 416)
        self.assertEqual(headers["content-range"], f"bytes */{size}")
        self.assertEqual(headers["accept-ranges"].lower(), "bytes")

    def test_multirange_and_malformed_requests_are_refused(self) -> None:
        with range_server.start_server(payload=PAYLOAD) as server:
            status, _, _ = bench.request(server.base_url, PATH,
                                         headers={"Range": "bytes=0-10,20-30"})
            self.assertEqual(status, 400)
            status, _, _ = bench.request(server.base_url, PATH, headers={"Range": "pages=1-2"})
            self.assertEqual(status, 400)
            status, _, _ = bench.request(server.base_url, PATH, method="PUT")
            self.assertEqual(status, 405)


class SegmentPlanTests(unittest.TestCase):
    CASES = [(1000, 3), (1000, 7), (1000, 16), (10, 4), (33, 5), (7, 16), (1, 16), (200_000, 7)]

    def test_plan_is_balanced_gap_free_and_clamped(self) -> None:
        for total, connections in self.CASES:
            with self.subTest(total=total, connections=connections):
                segments = bench.plan_segments(total, connections)
                self.assertTrue(segments)
                self.assertEqual(segments[0][0], 0)                       # starts at zero
                self.assertEqual(segments[-1][1], total - 1)              # last clamped to EOF
                for start, end in segments:
                    self.assertLessEqual(0, start)
                    self.assertLessEqual(start, end)
                    self.assertLess(end, total)
                for (start, end), (next_start, next_end) in zip(segments, segments[1:]):
                    self.assertEqual(next_start, end + 1, "gap or overlap between segments")
                    self.assertLess(start, next_start)
                sizes = [end - start + 1 for start, end in segments]
                self.assertEqual(sum(sizes), total)
                self.assertLessEqual(max(sizes) - min(sizes), 1, f"unbalanced: {sizes}")
                self.assertLessEqual(len(segments), max(1, connections))

    def test_plan_for_empty_file(self) -> None:
        self.assertEqual(bench.plan_segments(0, 8), [])

    def test_plan_rejects_bad_input(self) -> None:
        with self.assertRaises(ValueError):
            bench.plan_segments(-1, 4)
        with self.assertRaises(ValueError):
            bench.plan_segments(100, 0)


class EndToEndDownloadTests(unittest.TestCase):
    def test_multi_connection_download_is_byte_identical(self) -> None:
        # 200_000 is not divisible by 3, 7 or 9: exercises clamping and remainder handling.
        for connections in (3, 7, 9):
            with self.subTest(connections=connections):
                with range_server.start_server(payload=PAYLOAD) as server, \
                        tempfile.TemporaryDirectory(prefix="am-spike-test-") as workdir:
                    dest = os.path.join(workdir, f"out-{connections}.bin")
                    elapsed = bench.download_parallel(server.base_url, PATH, len(PAYLOAD),
                                                      connections, dest)
                    self.assertGreaterEqual(elapsed, 0.0)
                    with open(dest, "rb") as handle:
                        downloaded = handle.read()
                self.assertEqual(len(downloaded), len(PAYLOAD))
                self.assertEqual(hashlib.sha256(downloaded).hexdigest(),
                                 hashlib.sha256(PAYLOAD).hexdigest())
                self.assertEqual(downloaded, PAYLOAD)

    def test_single_stream_download_is_byte_identical(self) -> None:
        with range_server.start_server(payload=SMALL) as server, \
                tempfile.TemporaryDirectory(prefix="am-spike-test-") as workdir:
            dest = os.path.join(workdir, "single.bin")
            bench.download_single(server.base_url, PATH, dest)
            with open(dest, "rb") as handle:
                downloaded = handle.read()
        self.assertEqual(downloaded, SMALL)

    def test_slow_server_still_produces_a_correct_file(self) -> None:
        with range_server.start_server(payload=SMALL, delay_ms=20, chunk_bytes=16 * 1024) as server, \
                tempfile.TemporaryDirectory(prefix="am-spike-test-") as workdir:
            dest = os.path.join(workdir, "slow.bin")
            bench.download_parallel(server.base_url, PATH, len(SMALL), 4, dest)
            file_digest = bench.sha256_file(dest)
            with open(dest, "rb") as handle:
                downloaded = handle.read()
        self.assertEqual(downloaded, SMALL)
        self.assertEqual(file_digest, hashlib.sha256(SMALL).hexdigest())

    def test_probe_reads_size_and_range_support_from_head(self) -> None:
        with range_server.start_server(payload=SMALL) as server:
            size, accepts_ranges = bench.probe(server.base_url, PATH)
        self.assertEqual(size, len(SMALL))
        self.assertTrue(accepts_ranges)


if __name__ == "__main__":
    unittest.main(verbosity=2)
