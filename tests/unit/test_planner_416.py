"""V5 regression: an HTTP 416 probe reply must never publish an empty download.

``probe()`` confirms range support with ``GET Range: bytes=0-0``.  A server that answers
that probe with ``416 Requested Range Not Satisfiable`` says one of three things, and the
planner must read each one honestly:

* ``Content-Range: bytes */0``   - the resource really is empty  -> size 0 plan.
* ``Content-Range: bytes */4096`` - it rejected the probe of a non-empty resource
                                   -> full size, ranges disabled, single stream.
* no usable ``Content-Range``    - ambiguous -> an error, never a completed download.

The old code collapsed the last case to ``size 0``, which the engine then committed as a
successful empty file (``download.py`` ``plan.size == 0`` branch).  Fake responses only:
no sockets here.
"""

from __future__ import annotations

import os
import unittest

from amdownloader.engine import planner
from amdownloader.engine.errors import PermanentError

URL = "https://example.com/f.bin"


class FakeResponse:
    """The sliver of ``httpc.Response`` ``_probe_get``/``_plan_from_headers`` touch."""

    def __init__(self, status: int, headers: dict[str, str], url: str = URL,
                 reason: str = "Requested Range Not Satisfiable") -> None:
        self.status = status
        self.reason = reason
        self.url = url
        self.closed = False
        self._headers = {key.lower(): value for key, value in headers.items()}

    def header(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name.lower(), default)

    def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response

    def request(self, method: str, url: str, headers=None, auth=None) -> FakeResponse:
        return self.response


class Planner416Tests(unittest.TestCase):
    def _probe_get(self, headers: dict[str, str]) -> planner.DownloadPlan:
        response = FakeResponse(416, headers)
        try:
            return planner._probe_get(FakeConnection(response), URL, None, None)
        finally:
            self.assertTrue(response.closed, "the probe body must always be closed")

    def test_416_with_total_zero_is_a_genuinely_empty_resource(self) -> None:
        plan = self._probe_get({"Content-Range": "bytes */0"})
        self.assertEqual(plan.size, 0)
        self.assertFalse(plan.ranges_ok)

    def test_416_with_a_usable_total_keeps_the_real_size(self) -> None:
        plan = self._probe_get({"Content-Range": "bytes */4096"})
        self.assertEqual(plan.size, 4096, "a rejected probe must not shrink the resource")
        self.assertFalse(plan.ranges_ok, "ranges must be disabled: the server rejected one")

    def test_416_without_a_content_range_raises(self) -> None:
        """The V5 defect: this used to become a completed zero-byte download."""
        with self.assertRaises(PermanentError) as caught:
            self._probe_get({})
        self.assertIn("416", str(caught.exception))

    def test_416_with_an_unparsable_content_range_raises(self) -> None:
        with self.assertRaises(PermanentError):
            self._probe_get({"Content-Range": "bytes */*"})

    def test_the_error_carries_the_response_reason(self) -> None:
        with self.assertRaisesRegex(PermanentError, "Requested Range Not Satisfiable"):
            self._probe_get({})


class Engine416CommitTests(unittest.TestCase):
    """V5 through ``DownloadEngine.run``: a 416 must never reach the size-0 commit path.

    ``DownloadEngine.run`` has a branch that, for ``plan.size == 0``, closes the part file
    and commits it as a finished download without ever touching the network.  The old
    planner turned a 416-without-total into that size-0 plan, so a rejected probe produced a
    "successful" empty file.  This test drives the *real* ``run`` plan handling (only the
    probe transport and the worker phase are stubbed), so a regression in either module
    fails here.
    """

    def test_a_416_with_total_4096_cannot_commit_a_zero_byte_file(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from amdownloader.engine.download import DownloadEngine, EngineConfig
        from amdownloader.engine.errors import TransientError
        from amdownloader.util.paths import part_path

        with tempfile.TemporaryDirectory(prefix="amdl-416-") as folder:
            dest = Path(folder) / "f.bin"
            config = EngineConfig(url=URL, dest=dest, conns=1, min_segment_bytes=1)

            def fake_probe(*_args, **_kwargs) -> planner.DownloadPlan:
                response = FakeResponse(416, {"Content-Range": "bytes */4096"})
                return planner._probe_get(FakeConnection(response), URL, None, None)

            seen: dict[str, object] = {}

            def fake_run_workers(_self, part, plan, tasks, *, single_stream=False):
                seen["plan"] = plan
                seen["tasks"] = tasks
                seen["single_stream"] = single_stream
                raise TransientError("offline: this test never reaches the network")

            engine = DownloadEngine(config)
            with patch("amdownloader.engine.download.probe", side_effect=fake_probe), \
                    patch.object(DownloadEngine, "_run_workers", fake_run_workers):
                with self.assertRaises(TransientError):
                    engine.run()

            self.assertFalse(dest.exists(),
                             "a 416 probe must never be committed as a zero-byte file")
            committed = seen.get("plan")
            self.assertIsNotNone(committed, "the engine took the size-0 path and never ran")
            self.assertEqual(committed.size, 4096,
                             "the Content-Range total is the real size, not zero")
            self.assertFalse(committed.ranges_ok)
            self.assertTrue(seen["single_stream"],
                            "a server that rejected the range probe must be single stream")
            self.assertEqual([(t.start, t.end) for t in seen["tasks"]], [(0, 4095)])
            staged = part_path(os.fspath(dest))
            if staged.exists():
                self.assertEqual(staged.stat().st_size, 4096,
                                 "a staged part file must hold the real 4096 allotment, "
                                 "never the zero-byte artifact the old path committed")


if __name__ == "__main__":
    unittest.main()
