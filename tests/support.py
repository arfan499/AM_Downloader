"""Shared helpers for the test suites.

Nothing here reaches the internet: integration tests start
:class:`tools.testserver.server.TestHTTPServer` on ``127.0.0.1`` with an ephemeral port.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Iterable

from amdownloader.engine.download import (
    DownloadEngine,
    DownloadResult,
    EngineConfig,
    EngineProgress,
)
from amdownloader.engine.planner import DownloadPlan, probe
from amdownloader.engine.scheduler import SegmentScheduler
from tools.testserver.server import (
    RunningTestServer,
    ServerConfig,
    make_payload,
    start_server,
)

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
FAST_RETRY = {"retry_base": 0.002, "retry_cap": 0.005}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | os.PathLike[str]) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class TemporaryDirTestCase(unittest.TestCase):
    """A test case with a private scratch directory that is always removed."""

    tmp: Path

    def setUp(self) -> None:
        self._tmp_handle = tempfile.TemporaryDirectory(prefix="amdl-test-")
        self.tmp = Path(self._tmp_handle.name)
        self.addCleanup(self._tmp_handle.cleanup)


class ServerTestCase(TemporaryDirTestCase):
    """Starts local test servers and guarantees they are stopped."""

    def serve(self, **config: Any) -> RunningTestServer:
        server = start_server(ServerConfig(**config))
        self.addCleanup(server.stop)
        return server

    def payload_plan(self, server: RunningTestServer, **kwargs: Any) -> DownloadPlan:
        return probe(server.url("/file.bin"), **kwargs)


def run_engine(url: str, dest: Path, *, conns: int = 4, plan: DownloadPlan | None = None,
               progress_callback: Any = None,
               progress_store: Any = None,
               stop_event: threading.Event | None = None,
               **config_kwargs: Any) -> DownloadResult:
    """Run the engine with test-friendly timing defaults."""
    config_kwargs.setdefault("progress_every", 0.005)
    config_kwargs.setdefault("flush_interval", 0.05)
    config_kwargs.setdefault("idle_timeout", 0.2)
    config = EngineConfig(url=url, dest=Path(dest), conns=conns, **FAST_RETRY,
                          **config_kwargs)
    engine = DownloadEngine(config, plan=plan, progress_callback=progress_callback,
                            progress_store=progress_store, stop_event=stop_event)
    return engine.run()


class RecordingProgressStore:
    """Captures every checkpoint the engine persists."""

    def __init__(self) -> None:
        self.snapshots: list[tuple[list[tuple[int, int, int, int, bool]], int]] = []
        self.lock = threading.Lock()

    def save(self, tasks: Iterable[Any], total_bytes: int) -> None:
        rows = [(int(task.idx), int(task.start), int(task.end), int(task.pos), bool(task.done))
                for task in tasks]
        with self.lock:
            self.snapshots.append((rows, int(total_bytes)))

    def last_snapshot(self) -> list[tuple[int, int, int, int, bool]]:
        with self.lock:
            if not self.snapshots:
                return []
            return list(self.snapshots[-1][0])


def start_cli(url: str, output: Path, db_path: Path, *extra: str,
              conns: int = 4) -> subprocess.Popen[str]:
    """Launch the CLI as a child process (used for crash/resume tests)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"]
                                    if env.get("PYTHONPATH") else "")
    command = [sys.executable, "-m", "amdownloader", url, "-o", str(output),
               "--conns", str(conns), "--db", str(db_path), "--quiet", *extra]
    return subprocess.Popen(command, cwd=str(ROOT), env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def engine_progress_recorder(sink: list[EngineProgress]):
    def record(progress: EngineProgress) -> None:
        sink.append(progress)
    return record


__all__ = [
    "FAST_RETRY",
    "ROOT",
    "SRC",
    "RecordingProgressStore",
    "ServerTestCase",
    "TemporaryDirTestCase",
    "engine_progress_recorder",
    "make_payload",
    "run_engine",
    "sha256_bytes",
    "sha256_file",
    "start_cli",
]
