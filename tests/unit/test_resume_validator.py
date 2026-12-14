"""V2 regression: resume may only reuse bytes whose full validator still matches.

The saved ``*.amdl-part`` bytes belong to one remote object.  That object's identity is
the probe's *validator* - ``ETag`` when the server sends one, otherwise
``Last-Modified`` (``DownloadPlan.validator``) - because that is exactly what the engine
later sends in ``If-Range``.  Comparing only ETags lets a same-size replacement on a
Last-Modified-only server pass as unchanged, and the engine then merges old bytes with new
ones and calls the result complete.

These tests are pure engine-level checks on ``_starting_tasks``: real ``DownloadPlan``
objects, no sockets.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from amdownloader.engine.download import DownloadEngine, EngineConfig
from amdownloader.engine.planner import DownloadPlan
from amdownloader.engine.scheduler import SegmentScheduler
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.engine.worker import ConnectionWorker

SIZE = 4096
URL = "https://example.com/f.bin"


def _plan(*, etag: str | None = None, last_modified: str | None = None,
          size: int = SIZE, ranges_ok: bool = True) -> DownloadPlan:
    return DownloadPlan(size=size, ranges_ok=ranges_ok, etag=etag,
                        last_modified=last_modified, filename="f.bin", final_url=URL)


def _resume_tasks() -> list[SegmentTask]:
    """One task covering the whole file, half fetched."""
    return [SegmentTask(idx=0, start=0, end=SIZE - 1, pos=SIZE // 2)]


def _engine(plan: DownloadPlan, *, expected_validator: str | None,
            expected_size: int | None = SIZE,
            resume_tasks: list[SegmentTask] | None = None) -> DownloadEngine:
    config = EngineConfig(url=URL, dest=Path("unused.bin"), conns=2, min_segment_bytes=1)
    return DownloadEngine(config, plan=plan, expected_size=expected_size,
                          expected_validator=expected_validator,
                          resume_tasks=_resume_tasks() if resume_tasks is None else resume_tasks)


class ResumeValidatorTests(unittest.TestCase):
    def test_last_modified_only_change_forces_a_restart(self) -> None:
        """The V2 defect: a same-size replacement with no ETag must not merge bytes."""
        engine = _engine(_plan(last_modified='"new-lm"'), expected_validator='"old-lm"')
        tasks = engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1, "a changed Last-Modified must invalidate resume")
        self.assertNotEqual([task.pos for task in tasks], [SIZE // 2],
                            "the saved position must not be reused")
        self.assertEqual([task.start for task in tasks], [t.start for t in tasks])
        self.assertTrue(all(task.pos == task.start for task in tasks),
                        "a restart must hand out fresh full-range tasks")

    def test_identical_last_modified_validator_resumes(self) -> None:
        engine = _engine(_plan(last_modified='"same-lm"'), expected_validator='"same-lm"')
        tasks = engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 0)
        self.assertEqual([(t.idx, t.start, t.end, t.pos) for t in tasks],
                         [(0, 0, SIZE - 1, SIZE // 2)],
                         "an unchanged validator must keep the saved byte offsets")

    def test_etag_change_forces_a_restart(self) -> None:
        engine = _engine(_plan(etag='"v2"'), expected_validator='"v1"')
        engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1)

    def test_identical_etag_resumes(self) -> None:
        engine = _engine(_plan(etag='"v1"', last_modified='"moved-lm"'),
                         expected_validator='"v1"')
        tasks = engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 0, "the strong validator wins over Last-Modified")
        self.assertEqual([task.pos for task in tasks], [SIZE // 2])

    def test_no_expected_validator_at_all_forces_a_restart(self) -> None:
        """Nothing was persisted to compare against, so the saved bytes are unprovable."""
        engine = _engine(_plan(), expected_validator=None)
        engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1)

    def test_expected_validator_none_but_plan_has_one_forces_a_restart(self) -> None:
        engine = _engine(_plan(etag='"v1"'), expected_validator=None)
        engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1)

    def test_ranges_unsupported_still_forces_a_restart(self) -> None:
        """Existing behaviour must survive the generalisation."""
        engine = _engine(_plan(etag='"v1"', ranges_ok=False), expected_validator='"v1"')
        tasks = engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1)
        self.assertTrue(all(task.pos == task.start for task in tasks))

    def test_size_change_forces_a_restart(self) -> None:
        engine = _engine(_plan(etag='"v1"'), expected_validator='"v1"', expected_size=2048)
        engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1)

    def test_without_resume_tasks_a_start_is_not_counted(self) -> None:
        engine = _engine(_plan(), expected_validator=None, resume_tasks=[])
        engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 0)

    def test_expected_etag_keyword_is_still_accepted_as_an_alias(self) -> None:
        """``expected_etag`` stays a deprecated alias so out-of-tree callers keep working."""
        config = EngineConfig(url=URL, dest=Path("unused.bin"), conns=2, min_segment_bytes=1)
        engine = DownloadEngine(config, plan=_plan(etag='"v2"'), resume_tasks=_resume_tasks(),
                                expected_size=SIZE, expected_etag='"v1"')
        self.assertEqual(engine.expected_validator, '"v1"')
        engine._starting_tasks(engine.plan)
        self.assertEqual(engine.restarts, 1)


class _TransferAborted(Exception):
    """Sentinel: the fake connection stops ``_transfer`` right after the request."""


class _RecordingConnection:
    """Captures the headers of the request ``_transfer`` actually builds."""

    def __init__(self) -> None:
        self.headers: dict[str, str] | None = None
        self.method: str | None = None
        self.url: str | None = None
        self.close_count = 0

    def request(self, method: str, url: str, headers=None, auth=None):
        self.method = method
        self.url = url
        self.headers = dict(headers or {})
        raise _TransferAborted()

    def close(self) -> None:
        self.close_count += 1


class IfRangeHeaderTests(unittest.TestCase):
    """The header ``worker._transfer`` actually sends must be the plan's validator.

    ``_resume_is_stale`` and ``_transfer`` share one identity: the validator the probe
    reported for the object the bytes now come from.  These tests read the real request
    headers off a fake connection, so a worker that sent a hard-coded, dropped, or stale
    (persisted-but-changed) value would fail here - the pure ``_starting_tasks`` tests above
    cannot see the header at all.
    """

    def _capture(self, plan: DownloadPlan) -> _RecordingConnection:
        scheduler = SegmentScheduler([SegmentTask(idx=0, start=0, end=SIZE - 1)],
                                     max_workers=1, size=SIZE, min_segment_bytes=1)
        worker = ConnectionWorker(0, plan.final_url, scheduler, None, plan=plan,
                                  single_stream=False, timeout=1.0)
        self.addCleanup(worker.connection.close)
        connection = _RecordingConnection()
        worker.connection = connection  # type: ignore[assignment]
        with self.assertRaises(_TransferAborted):
            worker._transfer(SegmentTask(idx=0, start=0, end=SIZE - 1), object())
        self.assertEqual(connection.method, "GET")
        self.assertIsNotNone(connection.headers)
        return connection

    def test_a_last_modified_only_plan_sends_that_value_as_if_range(self) -> None:
        """The V2 case: an ETag-less server identifies the object by Last-Modified."""
        connection = self._capture(_plan(last_modified='"lm-1"'))
        self.assertEqual(connection.headers.get("If-Range"), '"lm-1"')
        self.assertEqual(connection.headers.get("Range"), f"bytes=0-{SIZE - 1}")

    def test_an_allowed_resume_sends_exactly_the_persisted_validator(self) -> None:
        plan = _plan(etag='"v1"')
        engine = _engine(plan, expected_validator='"v1"')
        tasks = engine._starting_tasks(plan)
        self.assertEqual(engine.restarts, 0, "an identical validator must keep the resume")
        self.assertEqual([task.pos for task in tasks], [SIZE // 2])
        connection = self._capture(plan)
        self.assertEqual(connection.headers.get("If-Range"), engine.expected_validator,
                         "a resumed request must carry the identity the saved bytes belong to")

    def test_a_changed_validator_restarts_and_never_sends_the_stale_one(self) -> None:
        """The V2 defect: Last-Modified changed, ETag absent - an ETag-only check saw nothing."""
        plan = _plan(last_modified='"lm-2"')
        engine = _engine(plan, expected_validator='"lm-1"')
        tasks = engine._starting_tasks(plan)
        self.assertEqual(engine.restarts, 1, "a changed validator must not resume")
        self.assertTrue(all(task.pos == task.start for task in tasks),
                        "the saved offsets must be discarded, not hidden behind If-Range")
        connection = self._capture(plan)
        self.assertEqual(connection.headers.get("If-Range"), '"lm-2"',
                         "the request must match the object currently being fetched")
        self.assertNotEqual(connection.headers.get("If-Range"), engine.expected_validator,
                            "the stale persisted validator must not be sent")

    def test_no_validator_at_all_sends_no_if_range_header(self) -> None:
        connection = self._capture(_plan())
        self.assertNotIn("If-Range", connection.headers)
        self.assertIn("Range", connection.headers,
                      "the range request itself must still be made")


if __name__ == "__main__":
    unittest.main()
