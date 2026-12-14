"""Engine orchestration: probe -> plan -> part file -> workers -> atomic commit.

This module is the composition point of the engine package.  It owns the download's
lifetime, the checkpoint cadence and restart policy; workers and the scheduler stay
network/queue focused.

Crash-safety order on every checkpoint:

1. Workers write frames and flush their own handle.
2. The engine ``fsync``-s the part file (separate descriptor, never a worker's handle).
3. Only then does it persist segment ``pos`` values through the progress store.

So the database can never point past bytes that are on disk.
"""

from __future__ import annotations

import hashlib
import os
import queue
import re
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from amdownloader.engine import playlist
from amdownloader.engine.autotune import GROWTH_GAIN, STARTING_CONNS, choose_workers
from amdownloader.engine.errors import (
    EngineStuckError,
    PermanentError,
    RangeIgnored,
    RateLimited,
    ResourceChanged,
    ResponseMismatch,
    TransientError,
)
from amdownloader.engine.httpc import HttpConnection, range_header, strip_sensitive_headers
from amdownloader.engine.planner import DownloadPlan, probe
from amdownloader.engine.ratelimit import TokenBucket
from amdownloader.engine.retry import (
    BASE_DELAY,
    MAX_DELAY,
    RATE_LIMITED,
    TRANSIENT,
    can_retry,
    classify_status,
    compute_delay,
    parse_retry_after,
)
from amdownloader.engine.scheduler import SegmentScheduler
from amdownloader.engine.segmenter import (
    MIN_SEGMENT_BYTES,
    SegmentTask,
    effective_connections,
    initial_tasks,
    verify_written,
)
from amdownloader.engine.worker import ConnectionWorker, WorkerStats
from amdownloader.fs.partfile import PartFile
from amdownloader.util.paths import part_path as default_part_path

PROGRESS_INTERVAL = 0.2
#: How often the auto-tuner re-decides the connection count.
TUNE_INTERVAL = 2.0


class ProgressStore(Protocol):
    """Persistence seam used by the engine (implemented by the CLI's repository)."""

    def save(self, tasks: Sequence[SegmentTask], total_bytes: int) -> None:
        ...


class NullProgressStore:
    """No-op store for tests and single-shot CLI runs without a database."""

    def save(self, tasks: Sequence[SegmentTask], total_bytes: int) -> None:
        _ = (tasks, total_bytes)


@dataclass(frozen=True, slots=True)
class EngineProgress:
    downloaded: int
    total: int | None
    speed: float
    active_workers: int
    elapsed: float
    restarts: int = 0
    # Playlist downloads where segment sizes are unknown cannot express progress in
    # bytes; they fill these two fields instead.  Additive with ``None`` defaults so
    # every existing consumer compiles and behaves identically.
    segments_done: int | None = None
    segments_total: int | None = None


@dataclass(slots=True)
class DownloadResult:
    path: str
    size: int
    sha256: str
    fetched_bytes: int
    elapsed: float
    complete: bool
    dial_downs: int = 0
    retries: int = 0
    restarts: int = 0
    error: str | None = None


@dataclass(slots=True)
class EngineConfig:
    url: str
    dest: Path
    conns: int = 8
    #: Let the engine pick the actual count from measured throughput, up to ``conns``.
    auto_tune: bool = True
    headers: Mapping[str, str] = field(default_factory=dict)
    auth: tuple[str, str] | None = None
    rate_limit: float | None = None
    timeout: float = 30.0
    min_segment_bytes: int = MIN_SEGMENT_BYTES
    flush_interval: float = 1.0
    flush_bytes: int = 4 * 1024 * 1024
    idle_timeout: float = 2.0
    fold_after: float = 2.0
    retry_base: float = BASE_DELAY
    retry_cap: float = MAX_DELAY
    user_agent: str | None = None
    max_restarts: int = 2
    part_path: Path | None = None
    progress_every: float = PROGRESS_INTERVAL
    #: Explicit proxy for every connection this download makes.  "" = resolve from the
    #: environment, "direct" = never proxy, otherwise a util.proxy spec (http/https/socks4/
    #: socks4a/socks5 with optional credentials).  Forwarded verbatim to ``HttpConnection``.
    proxy: str = ""
    #: Proxy password supplied separately from the spec (settings keep the password out of the
    #: stored URL).  Empty means the spec carries any credential itself.
    proxy_password: str = ""


class _StreamStop(Exception):
    """Internal: the engine asked a stream worker to stop at a frame boundary."""


_STREAM_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_STREAM_FRAME_BYTES = 64 * 1024


@dataclass(slots=True)
class _StreamContext:
    """Shared state for one playlist run (workers write through the engine lock)."""

    headers: dict[str, str]
    auth: tuple[str, str] | None
    limiter: TokenBucket | None
    lock: threading.Lock
    done: dict[int, int]
    connections: list[HttpConnection]
    errors: list[BaseException]
    checkpoint_path: Path
    digest: str
    parts_total: int
    fetched: int = 0
    written: int = 0
    retries: int = 0
    last_checkpoint_count: int = 0


class DownloadEngine:
    """Download one URL to one destination with resume and checkpointing."""

    def __init__(self, config: EngineConfig, plan: DownloadPlan | None = None,
                 resume_tasks: Sequence[SegmentTask] | None = None,
                 expected_validator: str | None = None,
                 expected_size: int | None = None,
                 progress_store: ProgressStore | None = None,
                 progress_callback: Callable[[EngineProgress], None] | None = None,
                 stop_event: threading.Event | None = None,
                 expected_etag: str | None = None) -> None:
        self.config = config
        self.plan = plan
        self.resume_tasks = list(resume_tasks) if resume_tasks else None
        #: The persisted strong-or-weak validator of the object the saved bytes belong to:
        #: ``record.etag or record.last_modified``, i.e. the same identity the engine puts in
        #: ``If-Range``.  ``None`` means "nothing was persisted to compare against", which is
        #: not the same as "the object is unchanged" - see :meth:`_resume_is_stale`.
        self.expected_validator = expected_validator
        if self.expected_validator is None and expected_etag is not None:
            # Deprecated alias kept for out-of-tree callers; it names only the strong half
            # of the validator, so it is strictly weaker than ``expected_validator``.
            self.expected_validator = expected_etag
        self.expected_size = expected_size
        self.progress_store: ProgressStore = progress_store or NullProgressStore()
        self.progress_callback = progress_callback
        self.stop_event = stop_event or threading.Event()
        self._workers: list[ConnectionWorker] = []
        # If shutdown joins fail, the live daemon worker may still hold a writer.
        # Keep its PartFile alive on this engine; never close/unlink it from run().
        self._stuck_parts: list[PartFile] = []
        self._workers_lock = threading.Lock()
        self._active_connections: set[HttpConnection] = set()
        self._connections_lock = threading.Lock()
        self.restarts = 0
        self._extra_fetched = 0
        self._dial_downs_seen = 0
        self._started = time.monotonic()

    # -- public ------------------------------------------------------------

    def request_stop(self) -> None:
        """Ask the engine to stop at frame boundaries and unblock sockets."""
        self.stop_event.set()
        self._abort_workers()

    pause = request_stop

    def run(self) -> DownloadResult:
        self._started = time.monotonic()
        try:
            plan = self.plan or self._probe()
        except TransientError:
            if not self.stop_event.is_set():
                raise
            return DownloadResult(
                path=os.fspath(self.config.dest), size=0, sha256="", fetched_bytes=0,
                elapsed=time.monotonic() - self._started, complete=False,
                dial_downs=self._dial_downs(), retries=self._retries(),
                restarts=self.restarts, error="stopped")
        if self.stop_event.is_set():
            return DownloadResult(
                path=os.fspath(self.config.dest), size=0, sha256="", fetched_bytes=0,
                elapsed=time.monotonic() - self._started, complete=False,
                dial_downs=self._dial_downs(), retries=self._retries(),
                restarts=self.restarts, error="stopped")
        self.plan = plan
        if plan.stream is not None:
            return self._run_stream(plan)
        tasks = self._starting_tasks(plan)
        part = PartFile(self._part_path(), plan.size,
                        flush_interval=self.config.flush_interval)
        single_stream = not plan.ranges_ok or plan.size is None
        mismatch_restarts = 0

        while True:
            try:
                if plan.size == 0:
                    part.close()
                    final = part.commit(self.config.dest, expected_size=0)
                    return self._finish_result(final, 0, complete=True, tasks=[])

                commit_size = plan.size
                if plan.size is None:
                    complete, fetched = self._run_append(part, plan)
                    tasks = []
                    commit_size = fetched
                else:
                    if single_stream:
                        tasks = [SegmentTask(idx=0, start=0, end=plan.size - 1)]
                    complete, tasks = self._run_workers(part, plan, tasks,
                                                        single_stream=single_stream)
                    fetched = self._fetched_bytes()
                if not complete:
                    self._checkpoint(part, tasks, stop=True)
                    part.close()
                    return DownloadResult(
                        path=os.fspath(self.config.dest), size=plan.size or 0, sha256="",
                        fetched_bytes=fetched, elapsed=time.monotonic() - self._started,
                        complete=False, dial_downs=self._dial_downs(),
                        retries=self._retries(), restarts=self.restarts,
                        error="stopped")
                if plan.size is not None and not verify_written(tasks, plan.size):
                    raise PermanentError("coverage check failed: not every byte was fetched")
                final = part.commit(self.config.dest, expected_size=commit_size)
                return self._finish_result(final, commit_size or fetched, complete=True,
                                           tasks=tasks)
            except ResourceChanged as exc:
                self.restarts += 1
                if self.restarts > self.config.max_restarts:
                    part.close()
                    raise PermanentError(
                        f"resource kept changing after {self.restarts} restarts: {exc}") from exc
                try:
                    plan = self._restart_plan(part)
                except TransientError:
                    if self.stop_event.is_set():
                        part.close()
                        return self._stopped_result(plan)
                    raise
                tasks = initial_tasks(plan.size or 0, self._connections(plan))
                single_stream = not plan.ranges_ok or plan.size is None
                part = self._fresh_part(plan)
            except RangeIgnored as exc:
                self.restarts += 1
                if self.restarts > self.config.max_restarts:
                    part.close()
                    raise PermanentError(f"server kept ignoring Range: {exc}") from exc
                try:
                    plan = replace(self._probe(), ranges_ok=False)
                except TransientError:
                    if self.stop_event.is_set():
                        part.close()
                        return self._stopped_result(plan)
                    raise
                single_stream = True
                tasks = initial_tasks(plan.size or 0, 1)
                self._discard_part(part)
                part = self._fresh_part(plan)
            except ResponseMismatch as exc:
                mismatch_restarts += 1
                if mismatch_restarts > 1:
                    part.close()
                    raise PermanentError(
                        f"server response failed validation twice: {exc}") from exc
                self.restarts += 1
                try:
                    plan = self._restart_plan(part)
                except TransientError:
                    if self.stop_event.is_set():
                        part.close()
                        return self._stopped_result(plan)
                    raise
                tasks = initial_tasks(plan.size or 0, self._connections(plan))
                single_stream = not plan.ranges_ok or plan.size is None
                part = self._fresh_part(plan)
            except TransientError:
                if not self.stop_event.is_set():
                    part.close()
                    raise
                part.close()
                return DownloadResult(
                    path=os.fspath(self.config.dest), size=plan.size or 0, sha256="",
                    fetched_bytes=self._fetched_bytes(), elapsed=time.monotonic() - self._started,
                    complete=False, dial_downs=self._dial_downs(), retries=self._retries(),
                    restarts=self.restarts, error="stopped")
            except EngineStuckError:
                self._stuck_parts.append(part)
                raise
            except BaseException:
                part.close()
                raise

    # -- startup -----------------------------------------------------------

    def _probe(self) -> DownloadPlan:
        return probe(self.config.url, headers=self.config.headers, auth=self.config.auth,
                     timeout=self.config.timeout,
                     user_agent=self.config.user_agent, stop_event=self.stop_event,
                     proxy=self.config.proxy, proxy_password=self.config.proxy_password,
                     register_connection=self._register_connection,
                     unregister_connection=self._unregister_connection)

    def _register_connection(self, connection: HttpConnection) -> bool:
        with self._connections_lock:
            accepted = not self.stop_event.is_set()
            if accepted:
                self._active_connections.add(connection)
        if not accepted:
            connection.abort()
        return accepted

    def _unregister_connection(self, connection: HttpConnection) -> None:
        with self._connections_lock:
            self._active_connections.discard(connection)

    def _starting_tasks(self, plan: DownloadPlan) -> list[SegmentTask]:
        if plan.size is None or plan.size == 0:
            return []
        resume = self.resume_tasks
        if resume:
            if self._resume_is_stale(plan):
                self.restarts += 1
            else:
                return [task.clone() for task in resume]
        return initial_tasks(plan.size, self._connections(plan))

    def _resume_is_stale(self, plan: DownloadPlan) -> bool:
        """True when the saved part bytes cannot be proven to belong to *plan*.

        The bytes already on disk are only reusable against the *same* remote object, and
        the only identity a server gives us is its validator: the ETag when it sends one,
        otherwise ``Last-Modified`` - exactly the value the worker later puts in
        ``If-Range``.  Comparing ETags alone was the defect: on a server that sends only
        ``Last-Modified``, a same-size replacement changed the weak validator while the
        (absent) ETag comparison stayed silent, so the engine kept the old head and pasted
        new bytes behind it and reported success.

        A missing ``expected_validator`` is stale too: with nothing persisted there is no
        way to prove the saved bytes belong here, and guessing is what mixed generations.
        """
        if not plan.ranges_ok:
            return True
        if self.expected_size is not None and self.expected_size != plan.size:
            return True
        if self.expected_validator is None:
            return True
        return self.expected_validator != plan.validator

    def _connections(self, plan: DownloadPlan) -> int:
        if plan.size is None:
            return 1
        return effective_connections(plan.size, self.config.conns,
                                     self.config.min_segment_bytes)

    def _part_path(self) -> Path:
        return Path(self.config.part_path) if self.config.part_path else default_part_path(
            self.config.dest)

    def _fresh_part(self, plan: DownloadPlan) -> PartFile:
        return PartFile(self._part_path(), plan.size,
                        flush_interval=self.config.flush_interval)

    def _stopped_result(self, plan: DownloadPlan) -> DownloadResult:
        return DownloadResult(
            path=os.fspath(self.config.dest), size=plan.size or 0, sha256="",
            fetched_bytes=self._fetched_bytes(), elapsed=time.monotonic() - self._started,
            complete=False, dial_downs=self._dial_downs(), retries=self._retries(),
            restarts=self.restarts, error="stopped")

    def _restart_plan(self, part: PartFile) -> DownloadPlan:
        self._discard_part(part)
        return self._probe()

    @staticmethod
    def _discard_part(part: PartFile) -> None:
        part.close()
        try:
            part.path.unlink()
        except FileNotFoundError:
            pass

    # -- parallel / single workers ----------------------------------------

    def _request_credentials(
            self, plan: DownloadPlan) -> tuple[dict[str, str], tuple[str, str] | None]:
        """Headers/auth safe to send to ``plan.final_url``.

        A redirect that changed the origin means the user's credentials were issued for a
        different host; sending them on every worker request would leak them.
        """
        headers = dict(self.config.headers)
        auth = self.config.auth
        if not plan.credentials_allowed:
            headers = strip_sensitive_headers(headers)
            auth = None
        return headers, auth

    def _run_workers(self, part: PartFile, plan: DownloadPlan, tasks: list[SegmentTask],
                     single_stream: bool) -> tuple[bool, list[SegmentTask]]:
        if plan.size is None:
            raise ValueError("worker mode requires a known size")
        request_headers, request_auth = self._request_credentials(plan)
        cap = 1 if single_stream else max(1, self._connections(plan))
        if single_stream:
            worker_count = 1
        elif self.config.auto_tune:
            worker_count = max(1, min(cap, STARTING_CONNS))
        else:
            worker_count = cap
        scheduler = SegmentScheduler(
            tasks, max_workers=worker_count, size=plan.size,
            min_segment_bytes=1 if single_stream else self.config.min_segment_bytes,
            idle_timeout=self.config.idle_timeout, fold_after=self.config.fold_after)
        limiter = (TokenBucket(self.config.rate_limit)
                   if self.config.rate_limit and self.config.rate_limit > 0 else None)

        def make_worker(index: int) -> ConnectionWorker:
            return ConnectionWorker(
                worker_id=index,
                url=plan.final_url,
                scheduler=scheduler,
                part_file=part,
                plan=plan,
                headers=request_headers,
                auth=request_auth,
                stop_event=self.stop_event,
                rate_limiter=limiter,
                timeout=self.config.timeout,
                single_stream=single_stream,
                retry_base=self.config.retry_base,
                retry_cap=self.config.retry_cap,
                proxy=self.config.proxy,
                proxy_password=self.config.proxy_password,
                register_connection=self._register_connection,
                unregister_connection=self._unregister_connection,
            )

        workers: list[ConnectionWorker] = [make_worker(index)
                                           for index in range(worker_count)]
        with self._workers_lock:
            self._workers = workers
        threads = [threading.Thread(target=worker.run, name=f"amdl-worker-{index}",
                                    daemon=True)
                   for index, worker in enumerate(workers)]
        for thread in threads:
            thread.start()

        last_checkpoint = time.monotonic()
        last_flushed_bytes = scheduler.downloaded()
        last_speed_time = self._started
        last_speed_bytes = 0
        last_tune = time.monotonic()
        best_speed = 0.0
        growth_baseline: float | None = None
        dial_downs_at_tune = scheduler.dial_downs
        speed = 0.0
        try:
            while True:
                if scheduler.error is not None:
                    break
                if self.stop_event.is_set():
                    scheduler.abort()
                    self._abort_workers()
                    break
                alive = any(thread.is_alive() for thread in threads)
                if not alive:
                    break
                downloaded = scheduler.downloaded()
                now = time.monotonic()
                if (now - last_checkpoint >= self.config.flush_interval
                        or downloaded - last_flushed_bytes >= self.config.flush_bytes):
                    self._checkpoint(part, scheduler.snapshot(), stop=False)
                    last_checkpoint = now
                    last_flushed_bytes = downloaded
                if now - last_speed_time >= 0.25:
                    speed = (downloaded - last_speed_bytes) / (now - last_speed_time)
                    self._emit_progress(downloaded, plan.size, speed,
                                        scheduler.active_workers())
                    last_speed_time = now
                    last_speed_bytes = downloaded
                if (self.config.auto_tune and not single_stream
                        and now - last_tune >= TUNE_INTERVAL):
                    best_speed = max(best_speed, speed)
                    gain = None
                    if growth_baseline is not None:
                        gain = speed / growth_baseline if growth_baseline > 0 else None
                    target = choose_workers(
                        current=len(workers), cap=cap, speed=speed, best_speed=best_speed,
                        rate_limited=scheduler.dial_downs > dial_downs_at_tune,
                        growth_gain=gain)
                    if gain is not None and gain < GROWTH_GAIN:
                        # Growth did not pay: stop experimenting above the level that worked.
                        cap = max(1, target)
                    growth_baseline = None
                    dial_downs_at_tune = scheduler.dial_downs
                    last_tune = now
                    if target > len(workers):
                        growth_baseline = speed if speed > 0 else best_speed
                    if target != len(workers):
                        scheduler.expand(target)
                        while len(workers) < target:
                            index = len(workers)
                            worker = make_worker(index)
                            workers.append(worker)
                            thread = threading.Thread(target=worker.run,
                                                      name=f"amdl-worker-{index}",
                                                      daemon=True)
                            threads.append(thread)
                            thread.start()
                        with self._workers_lock:
                            self._workers = list(workers)
                scheduler.fold_stale()
                if self.stop_event.wait(self.config.progress_every):
                    continue
        finally:
            if self.stop_event.is_set() or scheduler.error is not None:
                scheduler.abort()
                self._abort_workers()
            for thread in threads:
                thread.join(timeout=10.0)
            stuck = [thread for thread in threads if thread.is_alive()]
            if stuck:
                self._abort_workers()
                for thread in stuck:
                    thread.join(timeout=5.0)
            stuck = [thread for thread in threads if thread.is_alive()]
            if stuck:
                # A surviving worker may still write through the shared PartFile.
                # The run() owner retains it on EngineStuckError instead of closing it.
                raise EngineStuckError(_worker_diagnostics(stuck))
            # Bank the counters before dropping the workers: the result is built after this
            # block, and reading the (now empty) worker list reported fetched_bytes = 0.
            self._extra_fetched += sum(worker.stats.bytes_fetched for worker in workers)
            with self._workers_lock:
                self._workers = []

        snapshot = scheduler.snapshot()
        self._dial_downs_seen = scheduler.dial_downs
        if scheduler.error is not None:
            raise scheduler.error
        if self.stop_event.is_set():
            self._checkpoint(part, snapshot, stop=True)
            return False, snapshot
        if not scheduler.is_verified():
            raise PermanentError("workers finished but coverage is not verified")
        self._checkpoint(part, snapshot, stop=True)
        self._emit_progress(scheduler.downloaded(), plan.size, 0.0, 0)
        return True, snapshot

    def _run_append(self, part: PartFile, plan: DownloadPlan) -> tuple[bool, int]:
        """Unknown length (chunked): one append-only stream, no preallocation."""
        writer = part.writer(0)
        request_headers, request_auth = self._request_credentials(plan)
        limiter = (TokenBucket(self.config.rate_limit)
                   if self.config.rate_limit and self.config.rate_limit > 0 else None)
        fetched = 0
        attempt = 0
        try:
            while True:
                if self.stop_event.is_set():
                    return False, fetched
                writer.reposition(0)
                fetched = 0
                try:
                    connection = HttpConnection(timeout=self.config.timeout,
                                                proxy=self.config.proxy,
                                                proxy_password=self.config.proxy_password)
                    if not self._register_connection(connection):
                        return False, fetched
                    try:
                        response = connection.request("GET", plan.final_url,
                                                      headers=request_headers,
                                                      auth=request_auth)
                        try:
                            if response.status != 200:
                                raise TransientError(
                                    f"append download got HTTP {response.status}")
                            pos = 0
                            while True:
                                if self.stop_event.is_set():
                                    return False, fetched
                                try:
                                    data = response.read(64 * 1024)
                                except OSError:
                                    if self.stop_event.is_set():
                                        return False, fetched
                                    raise
                                if not data:
                                    break
                                writer.write(pos, data)
                                writer.flush()
                                pos += len(data)
                                fetched += len(data)
                                self._extra_fetched = fetched
                                if limiter is not None:
                                    limiter.acquire(len(data))
                                self._emit_progress(fetched, None, 0.0, 1)
                            writer.flush(durable=True)
                            os.truncate(part.path, fetched)
                            self._checkpoint(part, [], stop=True)
                            return True, fetched
                        finally:
                            response.close()
                    finally:
                        try:
                            connection.close()
                        finally:
                            self._unregister_connection(connection)
                except TransientError:
                    attempt += 1
                    if attempt >= 5:
                        raise
                    if self.stop_event.wait(min(2.0 ** attempt * 0.1, 2.0)):
                        return False, fetched
        finally:
            writer.close()

    # -- playlist (stream) execution ---------------------------------------

    def _run_stream(self, plan: DownloadPlan) -> DownloadResult:
        """Download an HLS/DASH stream in parallel into a single output file.

        Spool-then-concatenate, not one preallocated part file: HLS media playlists
        (and DASH templates without explicit byte ranges) never declare segment sizes
        before the fetch, so cumulative offsets cannot be computed up front, and an
        in-order writer fed by the pool would serialise completion to playlist order
        (head-of-line blocking) and defeat the entire point of parallel segments.
        Instead each segment is written to its own spool file the moment its worker
        finishes, and the pieces are concatenated once, in order, into the part file
        and atomically committed.  Peak disk use is therefore roughly 2x the output
        size (spool plus the assembled part file); both are removed on commit.

        Resume uses a JSON checkpoint next to the part file (see
        :mod:`amdownloader.engine.playlist`): completed segments are skipped on a
        re-add as long as their spool files survived, so no database columns are
        needed.  Progress is reported in bytes written plus segments done/total.
        """
        stream = plan.stream
        parts = stream.parts()
        part_path = self._part_path()
        spool_dir, checkpoint_path = playlist.stream_paths(part_path)
        completed = playlist.load_checkpoint(checkpoint_path, stream.digest)
        valid: dict[int, int] = {}
        for index, size in completed.items():
            if 0 <= index < len(parts):
                try:
                    if playlist.spool_part_path(spool_dir, index).stat().st_size == size:
                        valid[index] = size
                except OSError:
                    continue
        if completed and not valid:
            # Every recorded byte vanished with the spool: start clean rather than
            # carry a checkpoint that can no longer save any requests.
            playlist.clear_stream_state(part_path)
        request_headers, request_auth = self._request_credentials(plan)
        limiter = (TokenBucket(self.config.rate_limit)
                   if self.config.rate_limit and self.config.rate_limit > 0 else None)
        ctx = _StreamContext(
            headers=request_headers, auth=request_auth, limiter=limiter,
            lock=threading.Lock(), done=valid, connections=[], errors=[],
            checkpoint_path=checkpoint_path, digest=stream.digest, parts_total=len(parts),
            written=sum(valid.values()), last_checkpoint_count=len(valid))
        pending = [index for index in range(len(parts)) if index not in ctx.done]
        if pending:
            self._run_stream_workers(ctx, parts, spool_dir, pending)
        if self.stop_event.is_set():
            with ctx.lock:
                playlist.save_checkpoint(ctx.checkpoint_path, ctx.digest, ctx.done)
                ctx.last_checkpoint_count = len(ctx.done)
                written, fetched, retries = ctx.written, ctx.fetched, ctx.retries
            self._emit_stream_progress(ctx, written, 0.0, 0)
            return DownloadResult(
                path=os.fspath(self.config.dest), size=written, sha256="",
                fetched_bytes=fetched, elapsed=time.monotonic() - self._started,
                complete=False, retries=retries, restarts=self.restarts, error="stopped")
        if ctx.errors:
            # Honest failure: the spool and checkpoint stay on disk so a re-add
            # resumes instead of re-downloading everything.
            raise ctx.errors[0]
        missing = [index for index in range(len(parts)) if index not in ctx.done]
        if missing:
            raise TransientError(  # pragma: no cover - queue/worker invariant
                f"{len(missing)} stream segments finished without being recorded")
        final, total = self._assemble_stream(ctx, parts, spool_dir, part_path)
        with ctx.lock:
            self._extra_fetched += ctx.fetched
            retries = ctx.retries
        self._emit_progress(total, total, 0.0, 0,
                            segments_done=ctx.parts_total, segments_total=ctx.parts_total)
        return DownloadResult(
            path=os.fspath(final), size=total, sha256=sha256_file(final),
            fetched_bytes=self._fetched_bytes(), elapsed=time.monotonic() - self._started,
            complete=True, retries=retries, restarts=self.restarts)

    def _run_stream_workers(self, ctx: _StreamContext, parts: Sequence[playlist.StreamSegment],
                            spool_dir: Path, pending: Sequence[int]) -> None:
        spool_dir.mkdir(parents=True, exist_ok=True)
        tasks: queue.SimpleQueue[int] = queue.SimpleQueue()
        for index in pending:
            tasks.put(index)
        # Concurrency policy: the same ceiling as a normal download (``conns``, the
        # user's max connections).  The byte-range auto-tuner grows connections while
        # throughput per connection grows; whole-segment tasks have no partial range
        # to hand out, so the honest cap is min(conns, segments pending) and we start
        # there instead of ramping.
        worker_count = max(1, min(self.config.conns, len(pending)))
        threads = [threading.Thread(target=self._stream_worker_loop,
                                    args=(ctx, parts, spool_dir, tasks),
                                    name=f"amdl-stream-{index}", daemon=True)
                   for index in range(worker_count)]
        for thread in threads:
            thread.start()
        last_speed_time = self._started
        last_speed_bytes = ctx.written
        try:
            while True:
                now = time.monotonic()
                if now - last_speed_time >= 0.25:
                    downloaded = ctx.written
                    speed = ((downloaded - last_speed_bytes) / (now - last_speed_time)
                             if now > last_speed_time else 0.0)
                    active = sum(1 for thread in threads if thread.is_alive())
                    self._emit_stream_progress(ctx, downloaded, speed, active)
                    last_speed_time = now
                    last_speed_bytes = downloaded
                if ctx.errors or self.stop_event.is_set():
                    with ctx.lock:
                        connections = list(ctx.connections)
                    for connection in connections:
                        try:
                            connection.abort()
                        except BaseException:
                            pass
                if not any(thread.is_alive() for thread in threads):
                    break
                self.stop_event.wait(self.config.progress_every)
        finally:
            for thread in threads:
                thread.join(timeout=10.0)
            stuck = [thread for thread in threads if thread.is_alive()]
            if stuck:
                with ctx.lock:
                    connections = list(ctx.connections)
                for connection in connections:
                    try:
                        connection.abort()
                    except BaseException:
                        pass
                for thread in stuck:
                    thread.join(timeout=5.0)
                stuck = [thread for thread in threads if thread.is_alive()]
                if stuck:
                    raise EngineStuckError(_worker_diagnostics(stuck))

    def _stream_worker_loop(self, ctx: _StreamContext,
                            parts: Sequence[playlist.StreamSegment], spool_dir: Path,
                            tasks: "queue.SimpleQueue[int]") -> None:
        connection = HttpConnection(timeout=self.config.timeout,
                                    proxy=self.config.proxy,
                                    proxy_password=self.config.proxy_password)
        if not self._register_connection(connection):
            return
        with ctx.lock:
            ctx.connections.append(connection)
        try:
            while not self.stop_event.is_set() and not ctx.errors:
                try:
                    index = tasks.get_nowait()
                except queue.Empty:
                    break
                attempt = 0
                while True:
                    if self.stop_event.is_set() or ctx.errors:
                        break
                    try:
                        size = self._stream_fetch_part(ctx, connection, parts[index],
                                                       spool_dir, index)
                    except _StreamStop:
                        break
                    except RateLimited as exc:
                        with ctx.lock:
                            ctx.retries += 1
                        attempt += 1
                        if not can_retry(attempt):
                            with ctx.lock:
                                ctx.errors.append(exc)
                            break
                        if self._stream_backoff(
                                compute_delay(attempt - 1, exc.retry_after,
                                              base=self.config.retry_base,
                                              cap=self.config.retry_cap)):
                            break
                        continue
                    except TransientError as exc:
                        with ctx.lock:
                            ctx.retries += 1
                        attempt += 1
                        if not can_retry(attempt):
                            with ctx.lock:
                                ctx.errors.append(exc)
                            break
                        if self._stream_backoff(compute_delay(
                                attempt - 1, None, base=self.config.retry_base,
                                cap=self.config.retry_cap)):
                            break
                        connection.close()
                        continue
                    except BaseException as exc:
                        with ctx.lock:
                            if not ctx.errors:
                                ctx.errors.append(exc)
                        break
                    with ctx.lock:
                        ctx.done[index] = size
                        ctx.written += size
                        if (len(ctx.done) - ctx.last_checkpoint_count
                                >= playlist.CHECKPOINT_EVERY):
                            playlist.save_checkpoint(ctx.checkpoint_path, ctx.digest,
                                                     ctx.done)
                            ctx.last_checkpoint_count = len(ctx.done)
                    break
        finally:
            with ctx.lock:
                if connection in ctx.connections:
                    ctx.connections.remove(connection)
            try:
                connection.close()
            finally:
                self._unregister_connection(connection)

    def _stream_backoff(self, delay: float) -> bool:
        """Wait a retry delay; ``True`` when the stop event ended it."""
        if delay > 0 and self.stop_event.wait(delay):
            return True
        return self.stop_event.is_set()

    def _stream_fetch_part(self, ctx: _StreamContext, connection: HttpConnection,
                           segment: playlist.StreamSegment, spool_dir: Path,
                           index: int) -> int:
        if self.stop_event.is_set():
            raise _StreamStop
        headers = dict(ctx.headers)
        if segment.start is not None:
            headers["Range"] = range_header(segment.start, segment.end)
        response = connection.request("GET", segment.url, headers=headers, auth=ctx.auth)
        try:
            status = response.status
            expected = 206 if segment.start is not None else 200
            if status != expected:
                category = classify_status(status)
                if category == RATE_LIMITED:
                    raise RateLimited(f"HTTP {status} for a stream segment",
                                      retry_after=parse_retry_after(
                                          response.header("Retry-After")),
                                      status=status)
                if category == TRANSIENT:
                    raise TransientError(f"HTTP {status} for a stream segment")
                raise PermanentError(f"HTTP {status} for a stream segment")
            encoding = response.header("Content-Encoding")
            if encoding is not None and encoding.strip().lower() != "identity":
                raise PermanentError("A stream segment was sent with a transfer encoding")
            if segment.start is not None:
                match = _STREAM_CONTENT_RANGE_RE.match(
                    (response.header("Content-Range") or "").strip())
                if (not match or int(match.group(1)) != segment.start
                        or int(match.group(2)) != segment.end):
                    raise ResponseMismatch("a ranged stream segment came back with the "
                                           "wrong Content-Range")
            tmp_path = spool_dir / f"part-{index:06d}.tmp"
            size = 0
            try:
                with tmp_path.open("wb") as handle:
                    while True:
                        if self.stop_event.is_set():
                            raise _StreamStop
                        try:
                            data = response.read(_STREAM_FRAME_BYTES)
                        except OSError as exc:
                            if self.stop_event.is_set():
                                raise _StreamStop from exc
                            raise TransientError(f"stream segment read failed: {exc}") from exc
                        if not data:
                            break
                        handle.write(data)
                        size += len(data)
                        with ctx.lock:
                            ctx.fetched += len(data)
                        if ctx.limiter is not None:
                            ctx.limiter.acquire(len(data))
                    handle.flush()
                    os.fsync(handle.fileno())
                if segment.size is not None and size != segment.size:
                    raise ResponseMismatch(
                        f"stream segment sent {size} bytes, manifest says {segment.size}")
                os.replace(tmp_path, playlist.spool_part_path(spool_dir, index))
            except BaseException:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                # A failed or aborted body read can desynchronise the keep-alive
                # socket; drop it so the next part starts from a clean one.
                connection.close()
                raise
            return size
        finally:
            will_close = response.will_close
            response.close()
            if will_close:
                connection.close()

    def _assemble_stream(self, ctx: _StreamContext, parts: Sequence[playlist.StreamSegment],
                         spool_dir: Path, part_path: Path) -> tuple[Path, int]:
        with ctx.lock:
            sizes = dict(ctx.done)
        total = sum(sizes[index] for index in range(len(parts)))
        part = PartFile(part_path, total)
        try:
            writer = part.writer(0)
            try:
                cursor = 0
                for index in range(len(parts)):
                    with playlist.spool_part_path(spool_dir, index).open("rb") as handle:
                        while True:
                            chunk = handle.read(1024 * 1024)
                            if not chunk:
                                break
                            writer.write(cursor, chunk)
                            cursor += len(chunk)
            finally:
                writer.close()
            final = part.commit(self.config.dest, expected_size=total)
        except BaseException:
            part.close()
            raise
        playlist.clear_stream_state(part_path)
        return final, total

    def _emit_stream_progress(self, ctx: _StreamContext, downloaded: int, speed: float,
                              active: int) -> None:
        callback = self.progress_callback
        if callback is None:
            return
        with ctx.lock:
            segments_done = len(ctx.done)
        callback(EngineProgress(
            downloaded=downloaded, total=None, speed=speed, active_workers=active,
            elapsed=time.monotonic() - self._started, restarts=self.restarts,
            segments_done=segments_done, segments_total=ctx.parts_total))

    # -- checkpoints / results --------------------------------------------

    def _checkpoint(self, part: PartFile, tasks: Sequence[SegmentTask], stop: bool) -> None:
        part.fsync()
        total = (sum(int(task.pos) - task.start for task in tasks)
                 if tasks else self._extra_fetched)
        self.progress_store.save(tasks, total)

    def _emit_progress(self, downloaded: int, total: int | None, speed: float,
                       active: int, segments_done: int | None = None,
                       segments_total: int | None = None) -> None:
        callback = self.progress_callback
        if callback is None:
            return
        progress = EngineProgress(downloaded=downloaded, total=total, speed=speed,
                                  active_workers=active,
                                  elapsed=time.monotonic() - self._started,
                                  restarts=self.restarts,
                                  segments_done=segments_done,
                                  segments_total=segments_total)
        callback(progress)

    def _finish_result(self, final: Path, size: int, complete: bool,
                       tasks: Sequence[SegmentTask]) -> DownloadResult:
        digest = sha256_file(final)
        self._emit_progress(size, size, 0.0, 0)
        return DownloadResult(
            path=os.fspath(final), size=size, sha256=digest,
            fetched_bytes=self._fetched_bytes(), elapsed=time.monotonic() - self._started,
            complete=complete, dial_downs=self._dial_downs(), retries=self._retries(),
            restarts=self.restarts)

    # -- stats -------------------------------------------------------------

    def _workers_snapshot(self) -> list[ConnectionWorker]:
        with self._workers_lock:
            return list(self._workers)

    def _abort_workers(self) -> None:
        with self._connections_lock:
            connections = list(self._active_connections)
        for connection in connections:
            try:
                connection.abort()
            except BaseException:
                pass
        for worker in self._workers_snapshot():
            try:
                worker.abort()
            except BaseException:
                pass

    def _fetched_bytes(self) -> int:
        return self._extra_fetched + sum(worker.stats.bytes_fetched
                                         for worker in self._workers_snapshot())

    def _dial_downs(self) -> int:
        return self._dial_downs_seen

    def _retries(self) -> int:
        return sum(worker.stats.retries for worker in self._workers_snapshot())


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _worker_diagnostics(threads: Sequence[threading.Thread]) -> str:
    """Describe surviving workers without including request data or URLs."""
    frames = sys._current_frames()
    details: list[str] = []
    for thread in threads:
        frame = frames.get(thread.ident) if thread.ident is not None else None
        stack = "".join(traceback.format_stack(frame)) if frame is not None else "<no frame>"
        # Bound exception/log output while retaining the useful top of the stack.
        details.append(f"{thread.name} (ident={thread.ident}, alive={thread.is_alive()}):\n{stack[-6000:]}")
    return f"{len(threads)} worker thread(s) survived shutdown joins; " + "\n".join(details)


__all__ = [
    "DownloadEngine",
    "DownloadResult",
    "EngineConfig",
    "EngineProgress",
    "NullProgressStore",
    "ProgressStore",
    "sha256_file",
]
