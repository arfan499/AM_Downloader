"""Parallel-Range vs single-stream throughput benchmark for AM Downloader (spike).

Downloads the same file with a plain single-stream GET (baseline) and with N concurrent threaded
Range requests for N in {1,4,8,16}, writes each result to disk, verifies the SHA-256 against the
source, and prints a throughput table. Exits non-zero if any hash does not match.

Stdlib only. The server is generated in memory by ``range_server`` and shut down in a ``finally``.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import os
import sys
import tempfile
import threading
import time

import range_server

DEFAULT_PATH = "/file.bin"
READ_CHUNK = 64 * 1024


# --------------------------------------------------------------------------- helpers


def split_base_url(base_url: str) -> tuple[str, int]:
    """``http://127.0.0.1:54321`` -> ``("127.0.0.1", 54321)``."""
    hostport = base_url.split("//", 1)[-1].rstrip("/")
    host, _, port = hostport.partition(":")
    if not host or not port:
        raise ValueError(f"unusable base url {base_url!r}")
    return host, int(port)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1 << 20)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def plan_segments(total_size: int, connections: int) -> list[tuple[int, int]]:
    """Split ``total_size`` into at most ``connections`` inclusive ``(start, end)`` ranges.

    Balanced to within one byte, gap-free and overlap-free, last segment clamped to the file end.
    A file smaller than the requested connection count gets one byte per connection.
    """
    if total_size < 0:
        raise ValueError("total_size must be >= 0")
    if connections < 1:
        raise ValueError("connections must be >= 1")
    if total_size == 0:
        return []
    count = min(connections, total_size)
    base, extra = divmod(total_size, count)
    segments: list[tuple[int, int]] = []
    start = 0
    for index in range(count):
        length = base + (1 if index < extra else 0)
        segments.append((start, start + length - 1))
        start += length
    return segments


def request(base_url: str, path: str = DEFAULT_PATH, method: str = "GET",
            headers: dict[str, str] | None = None,
            timeout: float = 30.0) -> tuple[int, dict[str, str], bytes]:
    """One request, one connection. Returns ``(status, lowercased-headers, body)``."""
    host, port = split_base_url(base_url)
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        body = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, body
    finally:
        conn.close()


def probe(base_url: str, path: str = DEFAULT_PATH,
          timeout: float = 30.0) -> tuple[int, bool]:
    """HEAD the target: returns ``(content_length, accepts_ranges)``."""
    status, headers, _ = request(base_url, path, method="HEAD", timeout=timeout)
    if status != 200:
        raise RuntimeError(f"HEAD {path} returned {status}, expected 200")
    length = int(headers.get("content-length", "-1"))
    if length < 0:
        raise RuntimeError("HEAD response carried no Content-Length")
    return length, headers.get("accept-ranges", "").lower() == "bytes"


# --------------------------------------------------------------------------- downloads


def download_parallel(base_url: str, path: str, total_size: int, connections: int,
                      dest_path: str, timeout: float = 300.0) -> float:
    """Fetch ``total_size`` bytes over ``connections`` concurrent Range requests.

    Writes straight into ``dest_path`` at each segment offset. Returns elapsed seconds.
    Raises if any segment fails or a thread does not finish.
    """
    segments = plan_segments(total_size, connections)
    if not segments:
        with open(dest_path, "wb"):
            pass
        return 0.0

    with open(dest_path, "wb") as handle:
        handle.truncate(total_size)

    host, port = split_base_url(base_url)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def worker(index: int, start: int, end: int) -> None:
        expected = end - start + 1
        try:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            try:
                conn.request("GET", path, headers={"Range": f"bytes={start}-{end}"})
                response = conn.getresponse()
                if response.status != 206:
                    raise RuntimeError(f"segment {index}: status {response.status}, expected 206")
                with open(dest_path, "r+b") as out:
                    out.seek(start)
                    remaining = expected
                    while remaining > 0:
                        piece = response.read(min(READ_CHUNK, remaining))
                        if not piece:
                            raise RuntimeError(f"segment {index}: short body, "
                                               f"{expected - remaining} of {expected} bytes")
                        out.write(piece)
                        remaining -= len(piece)
                    out.flush()
            finally:
                conn.close()
        except BaseException as exc:  # noqa: BLE001 - reported to the caller below
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i, start, end), name=f"seg-{i}",
                                daemon=False)
               for i, (start, end) in enumerate(segments)]

    started = time.perf_counter()
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=timeout)
    finally:
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=1.0)
    elapsed = time.perf_counter() - started

    alive = [t.name for t in threads if t.is_alive()]
    if alive:
        raise RuntimeError(f"segments still running after {timeout}s: {alive}")
    if errors:
        raise RuntimeError(f"{len(errors)} segment(s) failed: {errors[0]!r}")
    return elapsed


def download_single(base_url: str, path: str, dest_path: str,
                    timeout: float = 300.0) -> float:
    """Plain single-stream full GET (no Range). Returns elapsed seconds."""
    host, port = split_base_url(base_url)
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    started = time.perf_counter()
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"full GET returned {response.status}, expected 200")
        with open(dest_path, "wb") as out:
            while True:
                piece = response.read(READ_CHUNK)
                if not piece:
                    break
                out.write(piece)
        return time.perf_counter() - started
    finally:
        conn.close()


def mb_per_second(byte_count: int, seconds: float) -> float:
    """MB/s with 1 MB = 1,000,000 bytes."""
    return byte_count / seconds / 1e6 if seconds > 0 else float("inf")


def format_speedup(base_seconds: float | None, seconds: float) -> str:
    """``1.94x`` relative to ``base_seconds``, or ``-`` when there is no baseline."""
    if base_seconds is None or seconds <= 0:
        return "-"
    return f"{base_seconds / seconds:.2f}x"


# --------------------------------------------------------------------------- CLI


def _parse_connection_list(text: str) -> list[int]:
    counts = sorted({int(part) for part in text.replace(" ", "").split(",") if part})
    if not counts or counts[0] < 1:
        raise argparse.ArgumentTypeError(f"bad --connections value {text!r}")
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare N concurrent HTTP Range downloads against a single stream.")
    parser.add_argument("--size-mb", type=float, default=32.0, help="file size in MiB")
    parser.add_argument("--delay-ms", type=float, default=10.0,
                        help="server sleep per served chunk (0 = unthrottled)")
    parser.add_argument("--chunk-kb", type=int, default=64,
                        help="server chunk size the delay applies to")
    parser.add_argument("--connections", default="1,4,8,16")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--no-baseline", action="store_true",
                        help="skip the single-stream full GET baseline")
    args = parser.parse_args(argv)

    counts = _parse_connection_list(args.connections)
    total_size = int(args.size_mb * 1024 * 1024)
    if total_size <= 0:
        parser.error("--size-mb must be > 0")

    payload = range_server.generate_file(total_size, seed=0)
    expected_digest = sha256_bytes(payload)
    per_conn_ceiling = (args.chunk_kb * 1024 / (args.delay_ms / 1000.0) / 1e6
                        if args.delay_ms > 0 else None)

    print("AM Downloader spike - parallel Range throughput benchmark")
    print(f"payload        : {total_size} bytes ({args.size_mb:g} MiB), sha256 {expected_digest}")
    print(f"server throttle: {args.delay_ms:g} ms per {args.chunk_kb} KiB chunk", end="")
    if per_conn_ceiling is not None:
        print(f" => approx {per_conn_ceiling:.2f} MB/s per connection")
    else:
        print(" => unthrottled (loopback only)")
    print("bandwidth unit : 1 MB = 1,000,000 bytes")
    print()
    header = f"{'mode':<10}{'conns':>6}{'seconds':>10}{'MB/s':>10}  {'sha256':<8}{'vs base':>9}"
    print(header)
    print("-" * len(header))

    rows: list[tuple[str, int, float, float, str]] = []
    failures = 0

    with tempfile.TemporaryDirectory(prefix="am-spike-bench-") as workdir:
        server = range_server.start_server(payload=payload, delay_ms=args.delay_ms,
                                          chunk_bytes=args.chunk_kb * 1024)
        try:
            probed_size, accepts_ranges = probe(server.base_url, timeout=args.timeout)
            if probed_size != total_size:
                raise RuntimeError(f"server advertises {probed_size} bytes, expected {total_size}")
            if not accepts_ranges:
                raise RuntimeError("server does not advertise Accept-Ranges: bytes")

            baseline = None
            if not args.no_baseline:
                dest = os.path.join(workdir, "full-get.bin")
                baseline = download_single(server.base_url, DEFAULT_PATH, dest,
                                           timeout=args.timeout)
                digest = sha256_file(dest)
                ok = digest == expected_digest
                failures += 0 if ok else 1
                rows.append(("full GET", 1, baseline, mb_per_second(total_size, baseline), digest))
                print(f"{'full GET':<10}{1:>6}{baseline:>10.3f}"
                      f"{mb_per_second(total_size, baseline):>10.2f}  "
                      f"{'PASS' if ok else 'FAIL':<8}{'1.00x':>9}")

            for count in counts:
                dest = os.path.join(workdir, f"seg-{count}.bin")
                seconds = download_parallel(server.base_url, DEFAULT_PATH, total_size, count,
                                            dest, timeout=args.timeout)
                digest = sha256_file(dest)
                ok = digest == expected_digest
                failures += 0 if ok else 1
                rows.append(("segmented", count, seconds, mb_per_second(total_size, seconds),
                             digest))
                print(f"{'segmented':<10}{count:>6}{seconds:>10.3f}"
                      f"{mb_per_second(total_size, seconds):>10.2f}  "
                      f"{'PASS' if ok else 'FAIL':<8}"
                      f"{format_speedup(baseline, seconds):>9}")
        finally:
            server.stop()

    print()
    verified = sum(1 for row in rows if row[4] == expected_digest)
    print(f"hash verification: {verified}/{len(rows)} runs byte-identical to the source "
          f"({expected_digest[:16]}...)")
    if rows:
        best = min(rows, key=lambda row: row[2])
        print(f"fastest          : {best[0]} with {best[1]} connection(s), "
              f"{best[2]:.3f}s, {best[3]:.2f} MB/s")
        single_segment = next((row[2] for row in rows
                               if row[0] == "segmented" and row[1] == 1), None)
        if not args.no_baseline and baseline is not None:
            print(f"best vs full GET : {format_speedup(baseline, best[2])} "
                  f"(single stream, no Range)")
        if single_segment is not None and single_segment != best[2]:
            print(f"best vs 1 conn   : {format_speedup(single_segment, best[2])} "
                  f"(same Range engine, one connection)")
    print("result           : " + ("PASS - every downloaded file matched the source sha256"
                                   if failures == 0 else f"FAIL - {failures} hash mismatch(es)"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
