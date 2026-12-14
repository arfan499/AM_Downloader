"""V2 regression at the CLI boundary: resume identity is the whole validator.

The engine (``DownloadEngine._resume_is_stale``) now discards saved bytes unless the
persisted validator ``etag or last_modified`` matches the fresh probe's
``DownloadPlan.validator``.  The CLI used to compare ETags only and pass
``expected_etag=existing.etag``, so on a Last-Modified-only server it handed the engine
``None``: the engine restarted from byte 0, but the CLI had already printed nothing, left
the stale ``*.amdl-part`` in place, and reported a resume that was not one.

These tests drive ``cli.main`` in-process with a seeded state database and a fake
probe/engine, and assert what the CLI hands to ``DownloadEngine``.
"""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from amdownloader import cli
from amdownloader.engine.download import DownloadResult
from amdownloader.engine.planner import DownloadPlan
from amdownloader.store.db import Database
from amdownloader.store.repository import (
    DownloadRecord,
    DownloadRepository,
    SegmentRecord,
    download_id_for,
)
from tests.support import TemporaryDirTestCase

URL = "https://example.com/f.bin"
SIZE = 4096
SAVED_POS = SIZE // 2
LM_OLD = "Mon, 01 Jan 2024 00:00:00 GMT"
LM_NEW = "Tue, 02 Jan 2024 00:00:00 GMT"


class _CapturingEngine:
    """Stand-in for DownloadEngine; records the constructor kwargs, completes at once."""

    def __init__(self, config: Any, **kwargs: Any) -> None:
        _CapturingEngine.kwargs = kwargs
        self.config = config
        self.progress_callback: Any = None

    def run(self) -> DownloadResult:
        return DownloadResult(path="f.bin", size=SIZE, sha256="0" * 64,
                              fetched_bytes=0, elapsed=0.0, complete=True)

    def request_stop(self) -> None:
        pass


class CliResumeIdentityTests(TemporaryDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        _CapturingEngine.kwargs = None
        self.db_path = self.tmp / "state.db"
        self.dest = (self.tmp / "f.bin").resolve()
        self.part_path = Path(str(self.dest) + ".amdl-part")

    def _seed_record(self, *, etag: str | None, last_modified: str | None) -> str:
        """A paused download with saved segments, plus a part file matching plan.size."""
        download_id = download_id_for(URL, self.dest)
        db = Database(os.fspath(self.db_path))
        try:
            repo = DownloadRepository(db)
            repo.upsert_download(DownloadRecord(
                id=download_id, url=URL, final_path=os.fspath(self.dest),
                part_path=os.fspath(self.dest) + ".amdl-part", size=SIZE,
                etag=etag, last_modified=last_modified, content_type=None,
                state="paused", conns=4))
            repo.save_segments(download_id, [
                SegmentRecord(idx=0, start=0, end=SIZE - 1, pos=SAVED_POS)])
        finally:
            db.close()
        self.part_path.write_bytes(b"x" * SIZE)
        return download_id

    def _run_main(self, plan: DownloadPlan) -> tuple[dict[str, Any], str, int]:
        stderr = io.StringIO()
        with patch.object(cli, "probe", return_value=plan), \
                patch.object(cli, "DownloadEngine", _CapturingEngine), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(stderr):
            code = cli.main([URL, "-o", os.fspath(self.dest), "--resume", "--quiet",
                             "--db", os.fspath(self.db_path)])
        return _CapturingEngine.kwargs, stderr.getvalue(), code

    def test_last_modified_only_change_clears_the_resume_before_the_engine(self) -> None:
        """The defect: a same-size replacement on a Last-Modified-only server."""
        self._seed_record(etag=None, last_modified=LM_OLD)
        plan = DownloadPlan(size=SIZE, ranges_ok=True, etag=None,
                            last_modified=LM_NEW, filename="f.bin", final_url=URL)
        kwargs, err, code = self._run_main(plan)
        self.assertEqual(code, 0)
        self.assertIsNotNone(kwargs)
        self.assertIsNone(kwargs["resume_tasks"],
                          "a changed validator must clear resume_tasks in the CLI")
        self.assertIsNone(kwargs["expected_validator"],
                          "a cleared resume must not hand the engine a stale identity")
        self.assertIn("restarting from byte 0", err,
                      "the CLI must say why the resume was dropped")
        self.assertFalse(self.part_path.exists(),
                         "the stale part file must be unlinked")

    def test_identical_last_modified_keeps_the_resume_and_its_validator(self) -> None:
        self._seed_record(etag=None, last_modified=LM_OLD)
        plan = DownloadPlan(size=SIZE, ranges_ok=True, etag=None,
                            last_modified=LM_OLD, filename="f.bin", final_url=URL)
        kwargs, err, code = self._run_main(plan)
        self.assertEqual(code, 0)
        self.assertIsNotNone(kwargs["resume_tasks"],
                             "an unchanged validator must keep the saved segments")
        self.assertEqual([task.pos for task in kwargs["resume_tasks"]], [SAVED_POS])
        self.assertEqual(kwargs["expected_validator"], LM_OLD,
                         "the ETag-less record must carry its Last-Modified as identity")
        self.assertNotIn("restarting", err)
        self.assertTrue(self.part_path.exists(),
                        "a kept resume must leave the part file alone")


if __name__ == "__main__":
    unittest.main()
