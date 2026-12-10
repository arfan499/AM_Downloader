"""End-to-end stream download tests: engine + playlist over a local HTTP server.

One threaded :class:`http.server.ThreadingHTTPServer` per test on
``127.0.0.1:0`` serving a generated HLS playlist (as ``text/plain`` under a
``.m3u8`` URL, so suffix-first detection is proven through the whole stack)
and eight 24 KiB segments.  Nothing here touches the internet.

Pinned-down properties:
(a) a full run concatenates the segments byte-exactly in playlist order and
    reports the run complete;
(b) at least two segment requests are genuinely in flight at once with
    ``conns=4`` (condition-variable rendezvous with a bounded wait, no long
    sleeps: a serialised engine fails the peak assertion);
(c) stop-then-resume on the same server: the stopped run keeps a usable
    spool and ``<part>.stream.json``, the re-run never re-fetches a
    completed segment (per-path request counts), the final bytes are still
    exact, and the spool/checkpoint are swept on success;
(d) an AES-128 playlist is refused through a full engine run with the exact
    :class:`PermanentError` sentence.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import threading
import time
import unittest
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from amdownloader.engine import playlist
from amdownloader.engine.download import DownloadEngine, EngineConfig
from amdownloader.engine.errors import PermanentError
from amdownloader.util.paths import part_path as default_part_path

SEGMENT_COUNT = 8
SEGMENT_SIZE = 24 * 1024
SERVE_DELAY_SECONDS = 0.02
#: Upper bound a segment request may spend waiting for a concurrent peer.
#: A serialised engine hits this bound and then fails the peak assertion.
BARRIER_WAIT_SECONDS = 1.0


def segment_bytes(index: int) -> bytes:
    unit = b"seg-%02d-" % index
    repeats = SEGMENT_SIZE // len(unit) + 1
    return (unit * repeats)[:SEGMENT_SIZE]


EXPECTED_BYTES = b"".join(segment_bytes(i) for i in range(SEGMENT_COUNT))

PLAYLIST_TEXT = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n#EXT-X-MEDIA-SEQUENCE:0\n"
    + "".join(f"#EXTINF:5.0,\nseg-{i}.ts\n" for i in range(SEGMENT_COUNT))
    + "#EXT-X-ENDLIST\n"
)

ENCRYPTED_TEXT = (
    "#EXTM3U\n#EXT-X-VERSION:3\n"
    '#EXT-X-KEY:METHOD=AES-128,URI="https://keys.example/k"\n'
    "#EXTINF:5.0,\nseg-0.ts\n#EXT-X-ENDLIST\n"
)

MANIFEST_PATH = "/playlist.m3u8"          # served as text/plain: suffix must win
ENCRYPTED_PATH = "/encrypted.m3u8"
MANIFEST_CTYPE = "text/plain; charset=utf-8"


class _State:
    """Mutable per-server counters and the concurrency rendezvous."""

    def __init__(self, *, barrier: bool, hold_after: int | None) -> None:
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.requests: dict[str, int] = defaultdict(int)
        self.inflight = 0
        self.peak = 0
        self.arrived = 0          # segment requests that reached the hold gate
        self.barrier = barrier
        self.hold_after = hold_after
        self.release = threading.Event()
        self.done = threading.Event()

    def count(self, path: str) -> int:
        with self.lock:
            self.requests[path] += 1
            return self.requests[path]


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # silence per-request stderr noise
        pass

    # -- helpers ---------------------------------------------------------

    def _respond(self, body: bytes, ctype: str, length: int | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length",
                         str(len(body) if length is None else length))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _manifest_body(self, path: str) -> bytes | None:
        if path == MANIFEST_PATH:
            return PLAYLIST_TEXT.encode("utf-8")
        if path == ENCRYPTED_PATH:
            return ENCRYPTED_TEXT.encode("utf-8")
        return None

    def _segment_index(self, path: str) -> int | None:
        if path.startswith("/seg-") and path.endswith(".ts"):
            try:
                index = int(path[len("/seg-"):-len(".ts")])
            except ValueError:
                return None
            if 0 <= index < SEGMENT_COUNT:
                return index
        return None

    # -- verbs ------------------------------------------------------------

    def do_HEAD(self) -> None:
        state: _State = self.server.state
        state.count(self.path)
        body = self._manifest_body(self.path)
        if body is None:
            self.send_error(404)
            return
        # Report the real length without a body (HEAD semantics).
        self._respond(b"", MANIFEST_CTYPE, length=len(body))

    def do_GET(self) -> None:
        state: _State = self.server.state
        state.count(self.path)
        body = self._manifest_body(self.path)
        if body is not None:
            # The probe's bytes=0-0 request arrives here too; ignoring the
            # range (a lying server) is fine: the stream path fetches whole.
            self._respond(body, MANIFEST_CTYPE)
            return
        index = self._segment_index(self.path)
        if index is None:
            self.send_error(404)
            return
        self._serve_segment(state, index)

    def _serve_segment(self, state: _State, index: int) -> None:
        deadline = time.monotonic() + BARRIER_WAIT_SECONDS
        hold = False
        with state.lock:
            state.inflight += 1
            state.peak = max(state.peak, state.inflight)
            state.arrived += 1
            arrived = state.arrived
            state.cond.notify_all()
            if state.barrier:
                # Wait (bounded) for a second concurrent request; a
                # serialised engine starves here and keeps peak at 1.
                while state.inflight < 2:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    state.cond.wait(remaining)
            hold = (state.hold_after is not None
                    and arrived >= state.hold_after
                    and not state.release.is_set())
        # Outside the lock: a parked request must not block counters or the
        # test's polling (cond.wait releases the lock; Event.wait would not).
        if hold:
            state.release.wait(timeout=15.0)
        try:
            time.sleep(SERVE_DELAY_SECONDS)
            self._respond(segment_bytes(index), "video/mp2t")
        except OSError:
            pass
        finally:
            with state.lock:
                state.inflight -= 1
                state.done.set()
                state.cond.notify_all()


class _QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # An aborted keep-alive socket after engine.stop() is expected noise.
        pass


class StreamDownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = TemporaryDirectory(prefix="amdl-stream-")
        self.addCleanup(self.tmp_dir.cleanup)
        self.tmp = Path(self.tmp_dir.name)
        self.server: _QuietServer | None = None
        self.thread: threading.Thread | None = None

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.state.release.set()
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5.0)
            self.assertFalse(self.thread.is_alive(), "server thread did not exit")

    # -- plumbing ----------------------------------------------------------

    def start(self, *, barrier: bool = False, hold_after: int | None = None) -> str:
        server = _QuietServer(("127.0.0.1", 0), _Handler)
        server.state = _State(barrier=barrier, hold_after=hold_after)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.server, self.thread = server, thread
        host, port = server.server_address[:2]
        return f"http://{host}:{port}"

    def engine(self, url: str, dest: Path, *, conns: int = 4) -> DownloadEngine:
        config = EngineConfig(
            url=url, dest=dest, conns=conns,
            retry_base=0.002, retry_cap=0.005,
            progress_every=0.02, flush_interval=0.05, idle_timeout=0.2,
            timeout=10.0,
        )
        return DownloadEngine(config)

    def run_in_thread(self, engine: DownloadEngine) -> tuple[threading.Thread, dict]:
        box: dict = {}

        def worker() -> None:
            try:
                box["result"] = engine.run()
            except BaseException as exc:  # noqa: BLE001 - re-raised in main thread
                box["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread, box

    def wait_until(self, predicate, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    # -- (a) + (b): full download, byte-exact, parallel --------------------

    def test_full_download_is_byte_exact_and_uses_parallel_segments(self):
        base = self.start(barrier=True)
        dest = self.tmp / "show.ts"
        engine = self.engine(base + MANIFEST_PATH, dest)
        result = engine.run()

        self.assertTrue(result.complete, f"engine error: {result.error!r}")
        self.assertEqual(Path(result.path), dest)
        written = dest.read_bytes()
        self.assertEqual(written, EXPECTED_BYTES)
        self.assertEqual(len(written), SEGMENT_COUNT * SEGMENT_SIZE)
        self.assertEqual(result.size, SEGMENT_COUNT * SEGMENT_SIZE)

        # Detection worked through the stack: a text/plain manifest under a
        # .m3u8 URL was downloaded as a stream and named after the playlist.
        self.assertEqual(result.sha256, _sha256(EXPECTED_BYTES))
        for index in range(SEGMENT_COUNT):
            self.assertEqual(self.server.state.requests[f"/seg-{index}.ts"], 1)

        # (b) The concurrency proof: two segment requests were in flight at
        # once. The handler rendezvous guarantees a serialised engine keeps
        # this at 1, so the assertion is a real gate, not a timing wish.
        self.assertGreaterEqual(self.server.state.peak, 2,
                                "segments were fetched one at a time")

        # Success sweeps the stream spool and checkpoint.
        part = default_part_path(dest)
        spool_dir, checkpoint = playlist.stream_paths(part)
        self.assertFalse(spool_dir.exists())
        self.assertFalse(checkpoint.exists())

    # -- (c): stop mid-run, resume on the same server ----------------------

    def test_stop_then_resume_reuses_completed_segments(self):
        base = self.start(hold_after=6)  # conns=4: >=2 segments provably done before stop
        dest = self.tmp / "movie.ts"
        part = default_part_path(dest)
        spool_dir, checkpoint = playlist.stream_paths(part)
        state = self.server.state

        first = self.engine(base + MANIFEST_PATH, dest)
        thread, box = self.run_in_thread(first)
        # With conns=4, segment requests 5 and 6 can only be issued by
        # workers that FINISHED (marked done) their first task, so
        # arrived >= 6 deterministically implies >= 2 recorded completions.
        self.assertTrue(
            self.wait_until(lambda: _arrived(state) >= 6),
            "server never saw 6 segment requests; the hold gate mis-timed")
        first.request_stop()
        state.release.set()
        thread.join(timeout=30.0)
        self.assertFalse(thread.is_alive(), "first engine.run did not return")
        self.assertNotIn("error", box, f"stopped run raised: {box.get('error')!r}")
        result = box["result"]
        self.assertFalse(result.complete)
        self.assertEqual(result.error, "stopped")

        # State kept for the resume: spool present, checkpoint present and
        # non-empty (>=2 guaranteed by the hold-gate ordering above).
        self.assertTrue(spool_dir.is_dir(), "spool dir missing after stop")
        self.assertTrue(checkpoint.is_file(), "checkpoint file missing after stop")
        data = json.loads(checkpoint.read_text(encoding="utf-8"))
        done_at_stop = {int(key): int(size) for key, size in data["done"].items()}
        self.assertGreaterEqual(len(done_at_stop), 2)
        for index, size in done_at_stop.items():
            self.assertEqual(playlist.spool_part_path(spool_dir, index).stat().st_size,
                             size)
        once = [path for path in state.requests
                if path.startswith("/seg-") and state.requests[path] == 1]
        self.assertTrue(once)

        # Resume: same server (same URLs -> same digest), same dest.
        second = self.engine(base + MANIFEST_PATH, dest)
        result2 = second.run()
        self.assertTrue(result2.complete, f"resumed run failed: {result2.error!r}")
        self.assertEqual(dest.read_bytes(), EXPECTED_BYTES)

        # Completed segments were fetched exactly once across BOTH runs.
        for index in done_at_stop:
            self.assertEqual(state.requests[f"/seg-{index}.ts"], 1,
                             f"segment {index} was re-fetched after resume")
        # Everything eventually landed and was swept.
        for index in range(SEGMENT_COUNT):
            self.assertGreaterEqual(state.requests[f"/seg-{index}.ts"], 1)
        self.assertFalse(spool_dir.exists())
        self.assertFalse(checkpoint.exists())

    # -- (d): encrypted playlist refused through the engine ----------------

    def test_encrypted_playlist_is_refused_with_the_exact_sentence(self):
        base = self.start()
        dest = self.tmp / "locked.ts"
        engine = self.engine(base + ENCRYPTED_PATH, dest)
        with self.assertRaises(PermanentError) as ctx:
            engine.run()
        self.assertEqual(str(ctx.exception), playlist.ENCRYPTED_MESSAGE)
        self.assertFalse(dest.exists())
        part = default_part_path(dest)
        spool_dir, checkpoint = playlist.stream_paths(part)
        self.assertFalse(spool_dir.exists())
        self.assertFalse(checkpoint.exists())


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _arrived(state: _State) -> int:
    """Segment requests that reached the server.

    With ``conns=4`` and the hold gate, the 5th and 6th segment requests can
    only be issued by workers that already finished (and recorded) their
    previous task, so ``_arrived >= 6`` is a deterministic lower bound of 2
    client-side completions at stop time.
    """
    with state.lock:
        return state.arrived


if __name__ == "__main__":
    unittest.main()
