"""Controllable HTTP/1.1 file server and measurement instrument for AM Downloader tests.

Every hostile behaviour the engine must survive is a knob here, so no test needs the
internet:

=====================  ===============================================================
knob                   behaviour
=====================  ===============================================================
``size``               payload length in bytes
``per_conn_bps``       throttle each connection
``chunk_bytes``        write granularity for throttling
``no_ranges``          ignore ``Range`` and advertise no range support
``ignore_range``       advertise ranges, but answer a ranged GET with 200 + full body
``fail_after``         drop the connection after N body bytes
``flaky``              probability (0..1) that a response is dropped early
``redirects``          number of 302 hops for ``/file.bin``
``auth``               require Basic credentials
``etag``               ETag value (``None`` disables it)
``honor_if_range``     answer 200 when ``If-Range`` does not match (default on)
``rate_limit_global``  more than N simultaneous requests -> 429 + ``Retry-After``
``chunked``            omit ``Content-Length`` (chunked transfer)
``lie_offset``         shift ``Content-Range`` by N bytes (lying server)
``truncate_ratio``     send only this fraction of the body, then reset (0..1)
``lie_encoding``       add a ``Content-Encoding`` header to a ranged response
=====================  ===============================================================

Run standalone:  python tools\\testserver\\server.py --size 64M --port 8123
"""

from __future__ import annotations

import argparse
import hashlib
import random
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_CHUNK_BYTES = 64 * 1024
_TILE_BYTES = 64 * 1024
_REDIRECT_RE = re.compile(r"^/r/(\d+)/(.*)$")


def _make_tile(seed: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < _TILE_BYTES:
        out += hashlib.sha256(b"am-downloader-testserver" + seed.to_bytes(8, "little")
                              + counter.to_bytes(8, "little")).digest()
        counter += 1
    return bytes(out[:_TILE_BYTES])


def make_payload(size: int, seed: int = 0) -> bytes:
    """Deterministic, incompressible-enough payload."""
    if size < 0:
        raise ValueError("size must be >= 0")
    tile = _make_tile(seed)
    reps, rem = divmod(size, len(tile))
    return tile * reps + tile[:rem]


@dataclass(slots=True)
class ServerConfig:
    size: int = 1024 * 1024
    seed: int = 0
    chunk_bytes: int = DEFAULT_CHUNK_BYTES
    per_conn_bps: float = 0.0
    no_ranges: bool = False
    ignore_range: bool = False
    fail_after: int | None = None
    flaky: float = 0.0
    redirects: int = 0
    auth: tuple[str, str] | None = None
    etag: str | None = '"v1"'
    honor_if_range: bool = True
    rate_limit_global: int | None = None
    fail_429_count: int = 0
    fail_429_ranges: int = 0
    chunked: bool = False
    lie_offset: int = 0
    truncate_ratio: float = 1.0
    lie_encoding: str | None = None
    content_disposition: str | None = None
    redirect_to: str | None = None


@dataclass(slots=True)
class RequestLogEntry:
    path: str
    method: str
    headers: dict[str, str]


class TestHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying mutable content and test counters."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256

    def __init__(self, config: ServerConfig, host: str = "127.0.0.1",
                 port: int = 0, payload: bytes | None = None) -> None:
        self.config = config
        self.lock = threading.Lock()
        self.payload = payload if payload is not None else make_payload(config.size, config.seed)
        self.etag = config.etag
        self.bytes_served = 0
        self.requests = 0
        self.status_counts: dict[int, int] = {}
        self.fail_429_budget = config.fail_429_count
        self.fail_429_range_budget = config.fail_429_ranges
        self.request_log: list[RequestLogEntry] = []
        self.active_requests = 0
        self.max_active_requests = 0
        self._mutation: tuple[int, bytes, str | None] | None = None
        super().__init__((host, port), TestRequestHandler)

    # -- content / counters ------------------------------------------------

    def snapshot(self) -> tuple[bytes, str | None]:
        with self.lock:
            return self.payload, self.etag

    def set_content(self, payload: bytes, etag: str | None = None) -> None:
        with self.lock:
            self.payload = payload
            self.etag = etag if etag is not None else self.etag

    def schedule_mutation(self, after_bytes: int, payload: bytes,
                          etag: str | None) -> None:
        """Swap body+validator once ``after_bytes`` bytes have been served."""
        with self.lock:
            self._mutation = (after_bytes, payload, etag)

    def maybe_mutate(self) -> None:
        with self.lock:
            mutation = self._mutation
            if mutation is not None and self.bytes_served >= mutation[0]:
                self.payload, self.etag = mutation[1], mutation[2]
                self._mutation = None

    def note_request(self, path: str, method: str, headers: dict[str, str]) -> None:
        with self.lock:
            self.requests += 1
            if len(self.request_log) < 2000:
                self.request_log.append(RequestLogEntry(path, method, dict(headers)))

    def note_status(self, status: int) -> None:
        with self.lock:
            self.status_counts[status] = self.status_counts.get(status, 0) + 1

    def add_served(self, amount: int) -> None:
        with self.lock:
            self.bytes_served += amount

    def begin_concurrent(self) -> bool:
        with self.lock:
            self.active_requests += 1
            self.max_active_requests = max(self.max_active_requests, self.active_requests)
            if self.fail_429_budget > 0:
                self.fail_429_budget -= 1
                return False
            limit = self.config.rate_limit_global
            return limit is None or self.active_requests <= limit

    def end_concurrent(self) -> None:
        with self.lock:
            self.active_requests = max(0, self.active_requests - 1)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        return f"http://{host}:{port}"


class TestRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AMTestServer/1.0"
    sys_version = ""

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self._handle(include_body=True)

    def do_HEAD(self) -> None:  # noqa: N802 - http.server API
        self._handle(include_body=False)

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        self._send_simple(405, {"Allow": "GET, HEAD"}, b"method not allowed\n")

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silence per-request logging."""

    # -- dispatch ----------------------------------------------------------

    def _handle(self, include_body: bool) -> None:
        server: TestHTTPServer = self.server  # type: ignore[assignment]
        headers = {key: value for key, value in self.headers.items()}
        server.note_request(self.path, self.command, headers)

        if server.config.auth is not None:
            expected = _basic_token(*server.config.auth)
            if self.headers.get("Authorization") != expected:
                server.note_status(401)
                self._send_simple(401, {"WWW-Authenticate": 'Basic realm="test"'},
                                  b"authentication required\n")
                return

        range_header_value = self.headers.get("Range")
        if range_header_value is not None and range_header_value.strip() != "bytes=0-0":
            with server.lock:
                take_range_429 = server.fail_429_range_budget > 0
                if take_range_429:
                    server.fail_429_range_budget -= 1
            if take_range_429:
                server.note_status(429)
                self._send_simple(429, {"Retry-After": "0"}, b"too many requests\n")
                return

        if not server.begin_concurrent():
            server.note_status(429)
            self._send_simple(429, {"Retry-After": "0"}, b"too many requests\n")
            server.end_concurrent()
            return
        try:
            server.maybe_mutate()
            if self._maybe_redirect():
                return
            self._serve(include_body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        finally:
            server.end_concurrent()

    def _maybe_redirect(self) -> bool:
        server: TestHTTPServer = self.server  # type: ignore[assignment]
        match = _REDIRECT_RE.match(self.path)
        if match:
            depth = int(match.group(1))
            rest = match.group(2) or "file.bin"
            if depth > 0:
                server.note_status(302)
                self._send_simple(302, {"Location": f"/r/{depth - 1}/{rest}"}, b"")
                return True
            self.path = "/" + rest
            return False
        if server.config.redirect_to and self.path in ("/file.bin", "/"):
            server.note_status(302)
            self._send_simple(302, {"Location": server.config.redirect_to}, b"")
            return True
        if server.config.redirects > 0 and self.path in ("/file.bin", "/"):
            server.note_status(302)
            hops = server.config.redirects
            self._send_simple(302, {"Location": f"/r/{hops - 1}/file.bin"}, b"")
            return True
        return False

    def _serve(self, include_body: bool) -> None:
        server: TestHTTPServer = self.server  # type: ignore[assignment]
        config = server.config
        payload, etag = server.snapshot()
        total = len(payload)
        status = 200
        start, end = 0, total - 1
        headers: dict[str, str] = {
            "Content-Type": "application/octet-stream",
            "Accept-Ranges": "none" if config.no_ranges else "bytes",
        }
        if etag is not None:
            headers["ETag"] = etag
        if config.content_disposition:
            headers["Content-Disposition"] = config.content_disposition

        range_header = self.headers.get("Range")
        use_range = bool(range_header) and not config.no_ranges and not config.ignore_range
        if use_range and config.honor_if_range:
            if_range = self.headers.get("If-Range")
            if if_range is not None and etag is not None and if_range != etag:
                use_range = False  # resource changed: fall back to a full 200
        if use_range:
            try:
                start, end = _parse_range(range_header or "", total)
            except _RangeNotSatisfiable:
                server.note_status(416)
                self._send_simple(416, {
                    "Content-Range": f"bytes */{total}",
                    "Accept-Ranges": "bytes",
                }, b"range not satisfiable\n")
                return
            except ValueError:
                server.note_status(400)
                self._send_simple(400, {"Accept-Ranges": "bytes"}, b"bad range\n")
                return
            status = 206
            claimed_start = start + config.lie_offset
            claimed_end = end + config.lie_offset
            headers["Content-Range"] = f"bytes {claimed_start}-{claimed_end}/{total}"
            if config.lie_encoding:
                headers["Content-Encoding"] = config.lie_encoding

        length = (end - start + 1) if total else 0
        if config.chunked:
            headers["Transfer-Encoding"] = "chunked"
        else:
            headers["Content-Length"] = str(length)

        self.send_response(status)
        server.note_status(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if not include_body or length == 0:
            return

        limit = length
        if config.fail_after is not None:
            limit = min(limit, config.fail_after)
        if config.truncate_ratio < 1.0:
            limit = min(limit, max(0, int(length * config.truncate_ratio)))
        if config.flaky > 0:
            rng = random.Random(hash((self.path, server.requests)) & 0xFFFFFFFF)
            if rng.random() < config.flaky:
                limit = min(limit, rng.randint(1, max(1, length - 1)))
        self._write_body(payload, start, length, limit)

    # -- body --------------------------------------------------------------

    def _write_body(self, payload: bytes, start: int, length: int, limit: int) -> None:
        server: TestHTTPServer = self.server  # type: ignore[assignment]
        config = server.config
        chunk = max(1, config.chunk_bytes)
        sent = 0
        try:
            while sent < length:
                amount = min(chunk, length - sent)
                if sent >= limit:
                    self._abort_connection()
                    return
                amount = min(amount, limit - sent)
                piece = payload[start + sent:start + sent + amount]
                if config.chunked:
                    self.wfile.write(f"{len(piece):X}\r\n".encode("ascii"))
                    self.wfile.write(piece)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(piece)
                self.wfile.flush()
                sent += len(piece)
                server.add_served(len(piece))
                if config.per_conn_bps > 0:
                    time.sleep(len(piece) / config.per_conn_bps)
            if config.chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True

    def _abort_connection(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    # -- helpers -----------------------------------------------------------

    def _send_simple(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                self.close_connection = True


class _RangeNotSatisfiable(ValueError):
    pass


def _parse_range(value: str, size: int) -> tuple[int, int]:
    spec = value.strip()
    if not spec.lower().startswith("bytes="):
        raise ValueError("unsupported range unit")
    units = spec[len("bytes="):].strip()
    if "," in units:
        raise ValueError("multiple ranges")
    first, sep, last = units.partition("-")
    if not sep:
        raise ValueError("malformed range")
    first, last = first.strip(), last.strip()
    if size <= 0:
        raise _RangeNotSatisfiable("empty resource")
    if not first:
        if not last.isdigit():
            raise ValueError("malformed suffix")
        suffix = int(last)
        if suffix <= 0:
            raise _RangeNotSatisfiable("empty suffix")
        return max(0, size - suffix), size - 1
    if not first.isdigit() or (last and not last.isdigit()):
        raise ValueError("malformed range")
    start = int(first)
    if start >= size:
        raise _RangeNotSatisfiable("start past end")
    end = int(last) if last else size - 1
    if end < start:
        raise ValueError("end before start")
    return start, min(end, size - 1)


def _basic_token(user: str, password: str) -> str:
    import base64
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode("ascii")


class RunningTestServer:
    """Handle for a server running in a background thread; a context manager."""

    def __init__(self, server: TestHTTPServer) -> None:
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever,
                                       kwargs={"poll_interval": 0.01},
                                       name="am-testserver", daemon=True)
        self._stopped = False

    def start(self) -> "RunningTestServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10.0)
        if self.thread.is_alive():  # pragma: no cover - defensive
            raise RuntimeError("test server thread did not stop")

    @property
    def base_url(self) -> str:
        return self.server.base_url

    def url(self, path: str = "/file.bin") -> str:
        return self.base_url + path

    @property
    def payload(self) -> bytes:
        return self.server.payload

    @property
    def bytes_served(self) -> int:
        with self.server.lock:
            return self.server.bytes_served

    @property
    def requests(self) -> int:
        with self.server.lock:
            return self.server.requests

    @property
    def status_counts(self) -> dict[int, int]:
        with self.server.lock:
            return dict(self.server.status_counts)

    @property
    def request_log(self) -> list[RequestLogEntry]:
        with self.server.lock:
            return list(self.server.request_log)

    @property
    def max_active_requests(self) -> int:
        with self.server.lock:
            return self.server.max_active_requests

    def set_content(self, payload: bytes, etag: str | None = None) -> None:
        self.server.set_content(payload, etag)

    def schedule_mutation(self, after_bytes: int, payload: bytes,
                          etag: str | None) -> None:
        self.server.schedule_mutation(after_bytes, payload, etag)

    def wait_for_bytes(self, amount: int, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.bytes_served >= amount:
                return True
            time.sleep(0.01)
        return False

    def __enter__(self) -> "RunningTestServer":
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()


def start_server(config: ServerConfig | None = None, *,
                 payload: bytes | None = None, host: str = "127.0.0.1",
                 port: int = 0) -> RunningTestServer:
    server = TestHTTPServer(config or ServerConfig(), host=host, port=port, payload=payload)
    return RunningTestServer(server).start()


def _parse_size(text: str) -> int:
    suffixes = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
    value = text.strip().lower()
    if value and value[-1] in suffixes:
        return int(float(value[:-1]) * suffixes[value[-1]])
    return int(float(value))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AM Downloader controllable test server")
    parser.add_argument("--size", type=_parse_size, default=64 * 1024 ** 2,
                        help="payload size in bytes (accepts 64M)")
    parser.add_argument("--size-mb", type=float, default=None)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--chunk-bytes", type=int, default=DEFAULT_CHUNK_BYTES)
    parser.add_argument("--per-conn-bps", type=float, default=0.0)
    parser.add_argument("--no-ranges", action="store_true")
    parser.add_argument("--ignore-range", action="store_true")
    parser.add_argument("--fail-after", type=int, default=None)
    parser.add_argument("--flaky", type=float, default=0.0)
    parser.add_argument("--redirect", type=int, default=0)
    parser.add_argument("--redirect-to", default=None,
                        help="absolute URL to 302 /file.bin to (cross-host tests)")
    parser.add_argument("--auth", default=None, help="user:pass")
    parser.add_argument("--etag", default='"v1"')
    parser.add_argument("--no-etag", action="store_true")
    parser.add_argument("--honor-if-range", action="store_true", default=True)
    parser.add_argument("--rate-limit-global", type=int, default=None)
    parser.add_argument("--fail-429", type=int, default=0,
                        help="answer the first N requests with HTTP 429 (deterministic)")
    parser.add_argument("--fail-429-ranges", type=int, default=0,
                        help="answer the first N ranged GETs with HTTP 429")
    parser.add_argument("--chunked", action="store_true")
    parser.add_argument("--lie-offset", type=int, default=0)
    parser.add_argument("--truncate-ratio", type=float, default=1.0)
    parser.add_argument("--lie-encoding", default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)

    size = int(args.size_mb * 1024 ** 2) if args.size_mb is not None else args.size
    auth = None
    if args.auth:
        user, _, password = args.auth.partition(":")
        auth = (user, password)
    flaky = args.flaky
    if flaky > 1.0:
        flaky /= 100.0
    config = ServerConfig(
        size=size, seed=args.seed, chunk_bytes=args.chunk_bytes,
        per_conn_bps=args.per_conn_bps, no_ranges=args.no_ranges,
        ignore_range=args.ignore_range, fail_after=args.fail_after, flaky=flaky,
        redirects=args.redirect, auth=auth,
        etag=None if args.no_etag else args.etag,
        honor_if_range=args.honor_if_range,
        rate_limit_global=args.rate_limit_global, fail_429_count=args.fail_429,
        fail_429_ranges=args.fail_429_ranges,
        chunked=args.chunked, lie_offset=args.lie_offset, truncate_ratio=args.truncate_ratio,
        lie_encoding=args.lie_encoding, redirect_to=args.redirect_to)
    runner = start_server(config, host=args.host, port=args.port)
    print(f"payload : {size} bytes")
    print(f"sha256  : {hashlib.sha256(runner.payload).hexdigest()}")
    print(f"serving : {runner.url('/file.bin')}   (Ctrl+C to stop)")
    try:
        while runner.thread.is_alive():
            runner.thread.join(timeout=0.5)
    except KeyboardInterrupt:
        print("\nstopping")
    finally:
        runner.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
