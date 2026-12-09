"""End-to-end engine runs against the local controllable server."""

from __future__ import annotations

import unittest
from pathlib import Path
import http.server
import socket
import threading
from unittest.mock import patch

from amdownloader.engine.httpc import Response
from amdownloader.engine.errors import EngineStuckError

from amdownloader.engine.download import DownloadEngine, EngineConfig
from amdownloader.engine.planner import DownloadPlan
from amdownloader.engine.retry import MAX_ATTEMPTS
from amdownloader.engine.segmenter import SegmentTask
from tests.support import (
    RecordingProgressStore,
    ServerTestCase,
    run_engine,
    sha256_bytes,
    sha256_file,
)


class DownloadEngineTests(ServerTestCase):
    def test_registry_refuses_connection_after_stop(self) -> None:
        engine = DownloadEngine(EngineConfig("http://localhost/", Path("unused")))
        engine.request_stop()
        class Connection:
            aborted = False
            def abort(self) -> None:
                self.aborted = True
        connection = Connection()
        self.assertFalse(engine._register_connection(connection))
        self.assertTrue(connection.aborted)

    def test_register_racing_stop_is_rejected(self) -> None:
        engine = DownloadEngine(EngineConfig("http://localhost/", Path("unused")))
        entered = threading.Event()
        continue_register = threading.Event()
        class Connection:
            aborted = False
            def abort(self) -> None: self.aborted = True
        connection = Connection()
        original_lock = engine._connections_lock
        class BlockingLock:
            def __enter__(self):
                original_lock.acquire()
                if threading.current_thread().name == "registrar":
                    entered.set()
                    continue_register.wait()
                return self
            def __exit__(self, *_args: object) -> None:
                original_lock.release()
        engine._connections_lock = BlockingLock()
        registered: list[bool] = []
        thread = threading.Thread(target=lambda: registered.append(
            engine._register_connection(connection)), name="registrar")
        thread.start()
        self.assertTrue(entered.wait(1))
        stop_thread = threading.Thread(target=engine.request_stop)
        stop_thread.start()
        self.assertTrue(engine.stop_event.wait(1))
        continue_register.set()
        thread.join(1)
        stop_thread.join(1)
        self.assertFalse(thread.is_alive(), "registrar thread must finish after stop race")
        self.assertFalse(stop_thread.is_alive(), "stop thread must finish after registration releases")
        self.assertEqual(registered, [False])
        self.assertTrue(connection.aborted)
        self.assertNotIn(connection, engine._active_connections)
        self.assertTrue(engine.stop_event.is_set())

    def test_registered_connection_is_aborted_when_stop_snapshots_registry(self) -> None:
        engine = DownloadEngine(EngineConfig("http://localhost/", Path("unused")))
        class Connection:
            aborted = False
            def abort(self) -> None: self.aborted = True
        connection = Connection()
        self.assertTrue(engine._register_connection(connection))
        engine.request_stop()
        self.assertTrue(connection.aborted)
        self.assertIn(connection, engine._active_connections)

    def test_probe_stop_during_backoff_interrupts_and_unregisters(self) -> None:
        from amdownloader.engine.errors import RateLimited
        engine = DownloadEngine(EngineConfig("http://localhost/", Path("unused")))
        connection = type("Connection", (), {
            "closed": False,
            "close": lambda self: setattr(self, "closed", True),
        })()
        registered: list[object] = []
        unregistered: list[object] = []
        wait_entered = threading.Event()
        original_register = engine._register_connection
        original_unregister = engine._unregister_connection
        def record_register(conn: object) -> bool:
            registered.append(conn)
            return original_register(conn)  # type: ignore[arg-type]
        def record_unregister(conn: object) -> None:
            unregistered.append(conn)
            original_unregister(conn)  # type: ignore[arg-type]
        def head(*_args: object) -> None:
            wait_entered.set()
            engine.stop_event.set()
            raise RateLimited("limited", retry_after=60)
        started = __import__("time").monotonic()
        with patch("amdownloader.engine.planner.HttpConnection", return_value=connection), \
             patch("amdownloader.engine.planner._probe_head", side_effect=head), \
             patch("amdownloader.engine.planner.compute_delay", return_value=60.0), \
             patch.object(engine, "_register_connection", side_effect=record_register), \
             patch.object(engine, "_unregister_connection", side_effect=record_unregister):
            from amdownloader.engine.errors import TransientError
            with self.assertRaisesRegex(TransientError, "download stopped"):
                engine._probe()
        self.assertTrue(wait_entered.is_set(), "probe must enter interruptible backoff")
        self.assertLess(__import__("time").monotonic() - started, 1.0,
                        "stop must interrupt the 60-second retry backoff")
        self.assertTrue(connection.closed, "probe must close its connection on stop")
        self.assertEqual(registered, [connection])
        self.assertEqual(unregistered, [connection])
        self.assertFalse(engine._active_connections)
        self.assertFalse(engine._workers_snapshot(), "stopped probe must not start workers")

    def test_append_stop_blocked_read_returns_incomplete_and_unregisters(self) -> None:
        # Contract seam: stop before an append request must refuse it without leaking.
        engine = DownloadEngine(EngineConfig("http://localhost/", Path("unused")))
        engine.request_stop()
        class Part:
            def writer(self, _index: int):
                return type("Writer", (), {"close": lambda self: None})()
        plan = DownloadPlan(None, False, None, None, "x", "http://localhost/")
        complete, fetched = engine._run_append(Part(), plan)
        self.assertFalse(complete)
        self.assertEqual(fetched, 0)
        self.assertFalse(engine._active_connections)

    def test_stop_during_append_body_read_closes_and_does_not_commit(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        class Writer:
            def reposition(self, _pos: int) -> None: pass
            def write(self, _pos: int, _data: bytes) -> None: pass
            def flush(self, durable: bool = False) -> None: pass
            def close(self) -> None: pass
        class Part:
            path = self.tmp / "append.part"
            def writer(self, _index: int) -> Writer: return Writer()
            def close(self) -> None: pass
        class ResponseStub:
            status = 200
            will_close = True
            def read(self, _n: int) -> bytes:
                entered.set()
                release.wait()
                raise OSError("socket closed")
            def close(self) -> None: pass
        class ConnectionStub:
            aborted = False
            def request(self, *_args: object, **_kwargs: object) -> ResponseStub:
                return ResponseStub()
            def abort(self) -> None: self.aborted = True
            def close(self) -> None: pass
        engine = DownloadEngine(EngineConfig("http://localhost/", self.tmp / "append.bin",
                                             timeout=0.5))
        conn = ConnectionStub()
        plan = DownloadPlan(None, False, None, None, "append.bin", "http://localhost/")
        part = Part()
        with patch("amdownloader.engine.download.HttpConnection", return_value=conn), \
             patch("amdownloader.engine.download.os.truncate") as truncate, \
             patch.object(engine, "_checkpoint") as checkpoint, \
             patch("amdownloader.engine.download.PartFile.commit") as commit:
            result: list[tuple[bool, int]] = []
            thread = threading.Thread(target=lambda: result.append(engine._run_append(part, plan)))
            thread.start()
            self.assertTrue(entered.wait(1))
            engine.request_stop()
            release.set()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [(False, 0)])
            self.assertTrue(conn.aborted)
            self.assertFalse(engine._active_connections)
            truncate.assert_not_called()
            checkpoint.assert_not_called()
            commit.assert_not_called()

    def test_stuck_worker_keeps_references_and_never_checkpoints_or_commits(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        class FakeWorker:
            def __init__(self, **_kwargs: object) -> None:
                self.stats = type("Stats", (), {"bytes_fetched": 0})()
            def run(self) -> None:
                entered.set()
                release.wait()
            def abort(self) -> None: pass
        plan = DownloadPlan(1, True, None, None, "x", "http://localhost/")
        engine = DownloadEngine(EngineConfig(plan.final_url, self.tmp / "stuck", conns=1,
                                             auto_tune=False, min_segment_bytes=1,
                                             progress_every=0.001), plan=plan)
        engine.stop_event.set()
        part = type("Part", (), {"fsync": lambda _self: None})()
        worker_threads: list[threading.Thread] = []
        real_thread = threading.Thread
        def capture_thread(*args: object, **kwargs: object) -> threading.Thread:
            thread = real_thread(*args, **kwargs)  # type: ignore[arg-type]
            worker_threads.append(thread)
            return thread
        try:
            with patch("amdownloader.engine.download.ConnectionWorker", FakeWorker), \
                 patch("amdownloader.engine.download.threading.Thread.join", lambda *_a, **_kw: None), \
                 patch("amdownloader.engine.download.threading.Thread", side_effect=capture_thread), \
                 patch.object(engine, "_checkpoint") as checkpoint, \
                 patch("amdownloader.engine.download.PartFile.commit") as commit:
                with self.assertRaises(EngineStuckError):
                    engine._run_workers(part, plan, [SegmentTask(0, 0, 0)],
                                        single_stream=False)
                self.assertTrue(entered.is_set())
                self.assertTrue(engine._workers_snapshot())
                self.assertEqual(len(worker_threads), 1, "worker thread reference must be retained")
                self.assertTrue(worker_threads[0].is_alive(), "stuck worker thread must remain alive")
                checkpoint.assert_not_called()
                commit.assert_not_called()
        finally:
            release.set()

    def test_stop_during_recovery_probe_returns_stopped(self) -> None:
        from amdownloader.engine.errors import TransientError
        plan = DownloadPlan(1, True, None, None, "x", "http://localhost/")
        engine = DownloadEngine(EngineConfig(plan.final_url, self.tmp / "recovery",
                                             conns=1, auto_tune=False, min_segment_bytes=1),
                                plan=plan)
        part = type("Part", (), {"close": lambda _self: None})()
        engine._run_workers = lambda *_a, **_kw: (_ for _ in ()).throw(
            __import__("amdownloader.engine.errors", fromlist=["RangeIgnored"]).RangeIgnored("ignored"))
        with patch.object(engine, "_probe", side_effect=lambda: (
                engine.stop_event.set(), (_ for _ in ()).throw(TransientError("download stopped")))[1]), \
             patch("amdownloader.engine.download.PartFile", return_value=part), \
             patch.object(engine, "_fresh_part") as fresh:
            result = engine.run()
        self.assertFalse(result.complete)
        self.assertEqual(result.error, "stopped")
        fresh.assert_not_called()

    def test_run_retains_partfile_when_worker_survives_shutdown(self) -> None:
        plan = DownloadPlan(1, True, None, None, "x", "http://localhost/")
        closed: list[bool] = []
        part_path = self.tmp / "stuck-run.amdl-part"
        sentinel = b"part bytes owned by the surviving worker"
        part_path.write_bytes(sentinel)
        class Part:
            path = part_path
            def close(self) -> None:
                closed.append(True)
                self.path.unlink(missing_ok=True)
        part = Part()
        engine = DownloadEngine(EngineConfig(plan.final_url, self.tmp / "stuck-run",
                                             conns=1, auto_tune=False, min_segment_bytes=1),
                                plan=plan)
        engine._run_workers = lambda *_a, **_kw: (_ for _ in ()).throw(EngineStuckError("live"))
        created_paths: list[Path] = []
        def make_part(path: Path, *_args: object, **_kwargs: object) -> Part:
            created_paths.append(path)
            return part
        with patch("amdownloader.engine.download.PartFile", side_effect=make_part):
            with self.assertRaises(EngineStuckError):
                engine.run()
        self.assertEqual(closed, [])
        self.assertIs(engine._stuck_parts[0], part)
        self.assertEqual(created_paths, [part_path], "run must use the expected part-file path")
        self.assertTrue(part_path.is_file(), "part file must remain present after stuck worker")
        self.assertEqual(part_path.read_bytes(), sentinel,
                         "retention must not replace, truncate, or delete the part file")

    def test_idle_read_timeout_retries_on_fresh_connection_byte_exact(self) -> None:
        size = 32
        requests: list[tuple[object, str]] = []
        partial_sent = threading.Event()
        retry_received = threading.Event()
        payload = b"0123456789abcdefghijklmnopqrstuv"

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle(self) -> None:
                try:
                    super().handle()
                except OSError:
                    # The engine intentionally closes the pending sibling socket.
                    pass

            def do_GET(self) -> None:
                range_header = self.headers["Range"]
                requests.append((self.connection, range_header))
                start, end = map(int, range_header.split("=")[1].split("-"))
                self.send_response(206)
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                if len(requests) == 1:
                    self.wfile.write(payload[start:start + 3])
                    self.wfile.flush()
                    partial_sent.set()
                    # Keep the first response idle until the client's configured read
                    # timeout causes a retry. The retry request is the synchronization point.
                    retry_received.wait(3)
                else:
                    retry_received.set()
                    self.wfile.write(payload[start:end + 1])
                    self.wfile.flush()

            def handle(self) -> None:
                try:
                    super().handle()
                except OSError:
                    # The engine intentionally closes the pending sibling socket.
                    pass

            def log_message(self, *_args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/file.bin"
        plan = DownloadPlan(size=size, ranges_ok=True, etag=None, last_modified=None,
                            filename="retry.bin", final_url=url)
        dest = self.tmp / "retry.bin"
        body_read_timeouts: list[type[BaseException]] = []
        original_read = Response.read

        def observe_body_read_timeout(response: Response, amount: int = 65536) -> bytes:
            try:
                return original_read(response, amount)
            except (socket.timeout, TimeoutError) as exc:
                if response.url == url and response.status == 206:
                    body_read_timeouts.append(type(exc))
                raise

        try:
            engine = DownloadEngine(EngineConfig(
                url=url, dest=dest, conns=1, auto_tune=False, min_segment_bytes=1,
                timeout=0.5, retry_base=0.01, retry_cap=0.01), plan=plan)
            with patch.object(Response, "read", observe_body_read_timeout):
                result = engine.run()
            self.assertTrue(result.complete)
            self.assertEqual(dest.read_bytes(), payload)
            self.assertTrue(body_read_timeouts,
                            "first 206 body read must observe the configured socket read timeout")
            self.assertTrue(partial_sent.is_set(), "first response must send partial bytes")
            self.assertTrue(retry_received.is_set(), "idle timeout must cause a retry request")
            self.assertGreaterEqual(len(requests), 2, "timeout must cause a retry")
            self.assertEqual(requests[0][1], "bytes=0-31")
            self.assertEqual(requests[1][1], "bytes=0-31", "retry must request the full range")
            self.assertIsNot(requests[0][0], requests[1][0], "timeout retry must use a fresh socket")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_request_stop_closes_socket_and_unblocks_worker_read(self) -> None:
        headers_sent = threading.Event()
        read_entered = threading.Event()
        release_handler = threading.Event()
        accepted: list[object] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(1024 * 1024))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self) -> None:
                self.send_response(206)
                self.send_header("Content-Length", str(1024 * 1024))
                self.send_header("Content-Range", "bytes 0-1048575/1048576")
                self.end_headers()
                self.wfile.flush()
                headers_sent.set()
                # Keep the body unavailable until teardown; never rely on a delay to
                # establish that the client is blocked in response.read().
                release_handler.wait()

            def log_message(self, *_args: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self) -> tuple[object, object]:
                request, address = super().get_request()
                accepted.append(request)
                return request, address

        server = Server(("127.0.0.1", 0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        stop_event = threading.Event()
        plan = DownloadPlan(size=1024 * 1024, ranges_ok=True, etag=None,
                            last_modified=None, filename="blocked.bin",
                            final_url=f"http://127.0.0.1:{server.server_port}/file.bin")
        engine = DownloadEngine(EngineConfig(
            url=plan.final_url, dest=self.tmp / "blocked.bin", conns=1,
            auto_tune=False, min_segment_bytes=1, progress_every=0.005,
            timeout=0.5, flush_interval=0.05), plan=plan, stop_event=stop_event)
        engine_done = threading.Event()
        abort_done = threading.Event()
        result: list[object] = []
        original_read = Response.read

        def observe_worker_read(response: Response, amount: int = 65536) -> bytes:
            if response.url == plan.final_url and response.status == 206:
                read_entered.set()
            return original_read(response, amount)

        def run_engine() -> None:
            try:
                result.append(engine.run())
            finally:
                engine_done.set()

        engine_thread = threading.Thread(target=run_engine, daemon=True)
        try:
            with patch.object(Response, "read", observe_worker_read):
                engine_thread.start()
                self.assertTrue(headers_sent.wait(3), "server did not send response headers")
                self.assertTrue(read_entered.wait(3), "worker did not enter response.read")
                self.assertTrue(accepted, "server did not accept the worker connection")
                workers = engine._workers_snapshot()
                self.assertTrue(workers, "engine did not register its worker")
                connection = workers[0].connection._conn
                self.assertIsNotNone(connection, "worker did not retain its HTTP connection")
                sock = connection.sock  # type: ignore[union-attr]
                self.assertIsNotNone(sock, "worker did not retain its connected client socket")
                abort_thread = threading.Thread(target=lambda: (engine.request_stop(), abort_done.set()), daemon=True)
                abort_thread.start()
                self.assertTrue(abort_done.wait(1), "abort caller blocked while worker read was active")
                self.assertTrue(engine_done.wait(2), "worker/engine did not exit within configured socket timeout")
            self.assertTrue(sock._closed, "cancellation must close the active client socket")
            engine_thread.join(timeout=1)
            self.assertFalse(engine_thread.is_alive(), "engine thread must be torn down after cancellation")
            self.assertEqual(len(result), 1)
            self.assertFalse(result[0].complete)  # type: ignore[union-attr]
        finally:
            release_handler.set()
            if engine_thread.is_alive():
                engine.request_stop()
                engine_thread.join(timeout=3)
            self.assertFalse(engine_thread.is_alive(), "engine thread leaked during cleanup")
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_repeated_mid_body_drops_with_progress_still_complete(self) -> None:
        # Regression: a connection that drops mid-body yet keeps advancing the file used to
        # burn one attempt per drop and fail after MAX_ATTEMPTS (5) even at ~90% complete.
        size = 4 * 1024 * 1024
        server = self.serve(size=size, seed=12, fail_after=300 * 1024)
        dest = self.tmp / "drops.bin"

        result = run_engine(server.url("/file.bin"), dest, conns=1,
                            min_segment_bytes=1)

        self.assertTrue(result.complete)
        self.assertEqual(dest.read_bytes(), server.payload)
        self.assertGreaterEqual(server.status_counts.get(206, 0), MAX_ATTEMPTS + 1,
                                "the fix must allow more than MAX_ATTEMPTS advancing drops")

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

        engine = DownloadEngine(EngineConfig(
            url=server.url("/file.bin"), dest=dest, conns=2, min_segment_bytes=1,
            retry_base=0.002, retry_cap=0.005, progress_every=0.005,
            flush_interval=0.05, idle_timeout=0.2), plan=plan)
        worker_threads: list[threading.Thread] = []
        real_thread = threading.Thread

        def capture_worker_thread(*args: object, **kwargs: object) -> threading.Thread:
            thread = real_thread(*args, **kwargs)  # type: ignore[arg-type]
            if thread.name.startswith("amdl-worker"):
                worker_threads.append(thread)
            return thread

        try:
            # Best-effort diagnostic snapshot: capture only threads created by this engine
            # invocation. Do not enumerate or join process-wide workers after a timeout.
            with patch("amdownloader.engine.download.threading.Thread",
                       side_effect=capture_worker_thread):
                result = engine.run()
        except EngineStuckError as exc:
            workers = engine._workers_snapshot()
            diagnostics = []
            for worker in workers:
                conn = worker.connection._conn
                sock = getattr(conn, "sock", None)
                diagnostics.append({
                    "worker_id": worker.worker_id,
                    "task": getattr(worker.scheduler, "_in_flight", None),
                    "retries": worker.stats.retries,
                    "connection_closed": worker.connection.closed,
                    "socket_timeout": sock.gettimeout() if sock is not None else None,
                    "socket_closed": getattr(sock, "_closed", None),
                })
            request_log = [
                (entry.method, entry.path, entry.headers.get("Range"),
                 entry.headers.get("If-Range")) for entry in server.request_log
            ]
            # Thread states and engine snapshots can change while collected; they are
            # diagnostic evidence only. Never wait here: EngineStuckError already follows
            # the engine's bounded shutdown waits, and these refs are engine-local.
            live_threads = [thread for thread in worker_threads if thread.is_alive()]
            self.fail(f"EngineStuckError: {exc}; requests={request_log!r}; "
                      f"workers={diagnostics!r}; live_engine_threads="
                      f"{[(t.name, t.ident) for t in live_threads]!r}; "
                      f"thread_snapshot=best-effort; temporary_directory={self.tmp}")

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
