"""One keep-alive connection worker.

A worker owns one socket for its whole life and reuses it for every successive ``Range``
request.  It validates every 206 against the exact range it asked for before trusting a
single byte, advances ``pos`` by bytes actually written, and classifies failures into the
typed retry policy.  It never touches SQLite: positions go to the scheduler, the engine
thread persists them after an ``fsync``.

Every ranged request carries ``If-Range`` so a resource that changes mid-transfer is
detected as :class:`ResourceChanged` rather than silently producing a mixed-generation
file.
"""

from __future__ import annotations

import http.client
import random
import re
import ssl
import threading
from collections.abc import Mapping
from dataclasses import dataclass

from amdownloader.engine.errors import (
    AuthError,
    PermanentError,
    RangeIgnored,
    RateLimited,
    ResourceChanged,
    ResponseMismatch,
    TransientError,
)
from amdownloader.engine.httpc import HttpConnection, Response, range_header
from amdownloader.engine.planner import DownloadPlan
from amdownloader.engine.ratelimit import TokenBucket
from amdownloader.engine.retry import (
    BASE_DELAY,
    MAX_DELAY,
    MAX_TASK_RECONNECTS,
    can_retry,
    compute_delay,
    parse_retry_after,
)
from amdownloader.engine.scheduler import SegmentScheduler
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.fs.partfile import PartFile, SegmentWriter

FRAME_BYTES = 64 * 1024
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def _int_header(value: str | None) -> int | None:
    """Parse an integer header; ``None`` for a missing or malformed value."""
    if value is None:
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


class _StopRequested(Exception):
    """Internal: the engine asked the worker to stop at a safe boundary."""


@dataclass(slots=True)
class WorkerStats:
    bytes_fetched: int = 0
    retries: int = 0
    rate_limits: int = 0
    mismatches: int = 0


class ConnectionWorker:
    """Download tasks from a :class:`SegmentScheduler` over one reused connection."""

    def __init__(self, worker_id: int, url: str, scheduler: SegmentScheduler,
                 part_file: PartFile, plan: DownloadPlan,
                 headers: Mapping[str, str] | None = None,
                 auth: tuple[str, str] | None = None,
                 stop_event: threading.Event | None = None,
                 rate_limiter: TokenBucket | None = None,
                 timeout: float = 30.0,
                 single_stream: bool = False,
                 retry_base: float = BASE_DELAY,
                 retry_cap: float = MAX_DELAY,
                 rng: random.Random | None = None,
                 environ: Mapping[str, str] | None = None,
                 proxy: str = "", proxy_password: str = "",
                 register_connection=None, unregister_connection=None) -> None:
        self.worker_id = worker_id
        self.url = url
        self.scheduler = scheduler
        self.part_file = part_file
        self.plan = plan
        self.headers = dict(headers or {})
        self.auth = auth
        self.stop_event = stop_event or threading.Event()
        self.rate_limiter = rate_limiter
        self.timeout = timeout
        self.single_stream = single_stream
        self.retry_base = retry_base
        self.retry_cap = retry_cap
        self.rng = rng or random.Random()
        self.stats = WorkerStats()
        # One HttpConnection for the worker's whole life.  It carries the resolved proxy, so every
        # reconnect inside _run_task (which reuses this same instance via _connection_for) stays on
        # the configured route.  ``proxy=""`` preserves the old environment-only behaviour exactly.
        self.connection = HttpConnection(timeout=timeout, environ=environ,
                                         proxy=proxy, proxy_password=proxy_password)
        self.register_connection = register_connection
        self.unregister_connection = unregister_connection
        self._writer: SegmentWriter | None = None

    # -- lifecycle ---------------------------------------------------------

    def run(self) -> None:
        """Worker thread entry point; returns on completion, abort or stop."""
        writer = self.part_file.writer()
        self._writer = writer
        try:
            while not self.stop_event.is_set() and not self.scheduler.aborted:
                task = self.scheduler.acquire(self.worker_id,
                                              timeout=self.scheduler.idle_timeout)
                if task is None:
                    break
                try:
                    self._run_task(task, writer)
                except _StopRequested:
                    self.scheduler.release(task, int(task.pos))
                    break
                except (RangeIgnored, ResourceChanged, PermanentError) as exc:
                    self.scheduler.abort(exc)
                    break
                except BaseException as exc:  # includes retry exhaustion; never swallowed
                    self.scheduler.abort(exc)
                    break
        finally:
            writer.close()
            try:
                self.connection.close()
            finally:
                if self.unregister_connection is not None:
                    self.unregister_connection(self.connection)
                self._writer = None

    def abort(self) -> None:
        """Unblock a worker from another thread (shutdown-safe)."""
        self.connection.abort()

    # -- task loop ---------------------------------------------------------

    def _run_task(self, task: SegmentTask, writer: SegmentWriter) -> None:
        attempt = 0
        reconnects = 0
        while True:
            if self.stop_event.is_set():
                raise _StopRequested
            writer.reposition(int(task.pos))
            before_pos = int(task.pos)
            before_fetched = self.stats.bytes_fetched
            try:
                self._transfer(task, writer)
                return
            except _StopRequested:
                raise
            except RateLimited as exc:
                self.stats.rate_limits += 1
                self.stats.retries += 1
                if self.scheduler.dial_down(self.worker_id):
                    self.scheduler.release(task, int(task.pos))
                    return
                attempt += 1
                if not can_retry(attempt):
                    raise
                self._sleep(compute_delay(attempt - 1, exc.retry_after,
                                          base=self.retry_base, cap=self.retry_cap,
                                          rng=self.rng))
            except ResponseMismatch as exc:
                self.stats.mismatches += 1
                self.stats.retries += 1
                attempt += 1
                if not can_retry(attempt):
                    raise
                self._sleep(compute_delay(attempt - 1, None, base=self.retry_base,
                                          cap=self.retry_cap, rng=self.rng))
                _ = exc
            except TransientError:
                self.stats.retries += 1
                # A ranged transfer that advanced the task and wrote bytes died mid-body:
                # every reconnect gets closer to the end, so this is progress, not a stuck
                # range.  Capture that before the single-stream reset below rewinds ``pos``.
                progressed = (not self.single_stream
                              and int(task.pos) > before_pos
                              and self.stats.bytes_fetched > before_fetched)
                if self.single_stream:
                    # A 200 response cannot resume at an offset; start this stream again.
                    task.pos = task.start
                    self.scheduler.update_progress(task, task.pos)
                reconnects += 1
                if reconnects > MAX_TASK_RECONNECTS:
                    raise TransientError(
                        f"gave up after {reconnects} reconnects for bytes "
                        f"{task.start}-{task.end}")
                if progressed:
                    # Refund the consecutive-failure budget and retry at once: the bytes
                    # already on disk are kept, so the next attempt starts from here.
                    attempt = 0
                else:
                    attempt += 1
                    if not can_retry(attempt):
                        raise
                self._sleep(compute_delay(0 if progressed else attempt - 1, None,
                                          base=self.retry_base, cap=self.retry_cap,
                                          rng=self.rng))

    def _sleep(self, seconds: float) -> None:
        if seconds > 0 and self.stop_event.wait(seconds):
            raise _StopRequested

    # -- transfer ----------------------------------------------------------

    def _transfer(self, task: SegmentTask, writer: SegmentWriter) -> None:
        registered = False
        if self.register_connection is not None:
            if not self.register_connection(self.connection):
                raise _StopRequested
            registered = True
        pos = int(task.pos)
        end = task.end
        request_headers = dict(self.headers)
        use_range = not self.single_stream
        if use_range:
            request_headers["Range"] = range_header(pos, end)
            validator = self.plan.validator
            if validator:
                request_headers["If-Range"] = validator

        response = self.connection.request("GET", self.plan.final_url,
                                           headers=request_headers, auth=self.auth)
        try:
            status = response.status
            if status == 206:
                self._read_range_206(response, task, writer, end)
            elif status == 200:
                if use_range:
                    if "If-Range" in request_headers:
                        raise ResourceChanged(
                            f"{self.plan.final_url} changed while downloading "
                            f"(If-Range rejected with 200)")
                    raise RangeIgnored(f"{self.plan.final_url} ignored Range with 200")
                self._read_single_200(response, task, writer)
            elif status == 416:
                # A valid range became invalid: on a resume this means the resource shrank.
                raise ResourceChanged(f"{self.plan.final_url} returned 416 for bytes {pos}-{end}")
            elif status == 429:
                raise RateLimited(
                    f"HTTP 429 from {self.plan.final_url}",
                    retry_after=parse_retry_after(response.header("Retry-After")),
                    status=429,
                )
            elif status in (401, 403):
                raise AuthError(f"HTTP {status} {response.reason} from {self.plan.final_url}")
            elif status in (404, 410):
                raise PermanentError(f"HTTP {status} {response.reason} from {self.plan.final_url}")
            elif 500 <= status < 600:
                raise TransientError(f"HTTP {status} {response.reason} from {self.plan.final_url}")
            else:
                raise PermanentError(f"unexpected HTTP {status} from {self.plan.final_url}")
        except BaseException:
            # A failure can leave the response body unread, which desynchronises a keep-alive
            # socket (the next request's status line would be leftover body bytes).  Drop
            # the connection and let the retry open a clean one.
            self.connection.close()
            raise
        finally:
            will_close = response.will_close
            response.close()
            if will_close:
                self.connection.close()
            if registered and self.unregister_connection is not None:
                self.unregister_connection(self.connection)

    def _read_range_206(self, response: Response, task: SegmentTask,
                        writer: SegmentWriter, requested_end: int) -> None:
        pos = int(task.pos)
        expected_length = requested_end - pos + 1
        content_range = response.header("Content-Range")
        match = _CONTENT_RANGE_RE.match((content_range or "").strip())
        if not match:
            raise ResponseMismatch(f"bad Content-Range {content_range!r} for bytes {pos}-{requested_end}")
        start, end, total = int(match.group(1)), int(match.group(2)), match.group(3)
        if start != pos or end != requested_end:
            raise ResponseMismatch(
                f"server sent bytes {start}-{end}, requested {pos}-{requested_end}")
        if total != "*" and self.plan.size is not None and int(total) != self.plan.size:
            raise ResourceChanged(
                f"resource size changed: server says {total}, plan says {self.plan.size}")
        content_length = _int_header(response.header("Content-Length"))
        if content_length != expected_length:
            raise ResponseMismatch(
                f"Content-Length {content_length!r} != {expected_length} "
                f"for bytes {pos}-{requested_end}")
        encoding = response.header("Content-Encoding")
        if encoding is not None and encoding.strip().lower() != "identity":
            raise ResponseMismatch(f"Content-Encoding {encoding!r} on a ranged response")

        self._read_exact(response, task, writer, expected_length)
        self.scheduler.complete(task)

    def _read_single_200(self, response: Response, task: SegmentTask,
                         writer: SegmentWriter) -> None:
        encoding = response.header("Content-Encoding")
        if encoding is not None and encoding.strip().lower() != "identity":
            raise ResponseMismatch(f"Content-Encoding {encoding!r} on a full response")
        expected_total = self.plan.size
        if expected_total is not None:
            content_length = _int_header(response.header("Content-Length"))
            if content_length is not None and content_length != expected_total:
                raise ResponseMismatch(
                    f"Content-Length {content_length} != planned size {expected_total}")
        remaining = None if expected_total is None else expected_total - int(task.pos)
        self._read_exact(response, task, writer, remaining,
                         require_all=expected_total is not None)
        self.scheduler.complete(task)

    def _read_exact(self, response: Response, task: SegmentTask,
                    writer: SegmentWriter, length: int | None,
                    require_all: bool = True) -> None:
        remaining = length
        write_pos = int(task.pos)
        while remaining is None or remaining > 0:
            if self.stop_event.is_set():
                raise _StopRequested
            amount = FRAME_BYTES if remaining is None else min(FRAME_BYTES, remaining)
            try:
                data = response.read(amount)
            except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
                if self.stop_event.is_set():
                    raise _StopRequested from exc
                # HTTPResponse's buffered reader is not safely resumable after a socket
                # timeout. _transfer closes this response/connection; retry starts fresh.
                raise TransientError(f"read failed at offset {write_pos}: {exc}") from exc
            if not data:
                break
            if remaining is not None and len(data) > remaining:
                raise ResponseMismatch(
                    f"server sent {len(data)} bytes past the end of the requested range")
            writer.write(write_pos, data)
            writer.flush()
            write_pos += len(data)
            if remaining is not None:
                remaining -= len(data)
            self.scheduler.update_progress(task, write_pos)
            self.stats.bytes_fetched += len(data)
            if self.rate_limiter is not None:
                self.rate_limiter.acquire(len(data))
            if write_pos > task.end:
                # A dynamic split shrank this range while the response was streaming.
                # The split task owns the rest; keep reading and the clamped scheduler
                # position would make us overwrite correct bytes with later ones.
                self.scheduler.complete(task)
                return
        if require_all and remaining is not None and remaining > 0:
            raise TransientError(
                f"short body at offset {write_pos}: {remaining} bytes missing")


__all__ = ["ConnectionWorker", "FRAME_BYTES", "WorkerStats"]
