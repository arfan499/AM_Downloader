"""Worker retry accounting: progress-bearing failures refund the budget, a valve bounds them.

These tests drive ``ConnectionWorker._run_task`` with a fake ``_transfer``; no socket is
opened, so the exact retry bookkeeping is observable without network timing.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from amdownloader.engine.errors import TransientError
from amdownloader.engine.planner import DownloadPlan
from amdownloader.engine.retry import MAX_ATTEMPTS
from amdownloader.engine.scheduler import SegmentScheduler
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.engine.worker import ConnectionWorker

SIZE = 1000


class _Writer:
    def reposition(self, _pos: int) -> None:
        pass

    def write(self, _pos: int, _data: bytes) -> None:
        pass

    def flush(self, durable: bool = False) -> None:
        pass


class WorkerRetryTests(unittest.TestCase):
    def _make_worker(self, task: SegmentTask, *, single_stream: bool = False
                     ) -> tuple[ConnectionWorker, SegmentScheduler]:
        plan = DownloadPlan(size=SIZE, ranges_ok=True, etag=None, last_modified=None,
                            filename="file.bin", final_url="http://127.0.0.1/file.bin")
        scheduler = SegmentScheduler([task], max_workers=1, size=SIZE, min_segment_bytes=1)
        worker = ConnectionWorker(
            0, plan.final_url, scheduler, part_file=None, plan=plan,
            single_stream=single_stream, timeout=1.0, retry_base=0.001, retry_cap=0.001)
        self.addCleanup(worker.connection.close)
        return worker, scheduler

    def _install(self, worker: ConnectionWorker, behaviour) -> list[int]:
        calls: list[int] = []

        def fake_transfer(task: SegmentTask, _writer: object) -> None:
            calls.append(int(task.pos))
            behaviour(task, len(calls))

        worker._transfer = fake_transfer  # type: ignore[method-assign]
        return calls

    def test_progress_bearing_failures_do_not_exhaust_budget(self) -> None:
        task = SegmentTask(idx=0, start=0, end=SIZE - 1)
        worker, scheduler = self._make_worker(task)
        failures = MAX_ATTEMPTS + 3

        def behaviour(task: SegmentTask, call: int) -> None:
            if call > failures:
                scheduler.complete(task)
                return
            start = int(task.pos)
            advanced = min(start + 100, task.end)
            scheduler.update_progress(task, advanced)
            worker.stats.bytes_fetched += advanced - start
            raise TransientError(f"short body at offset {advanced}")

        calls = self._install(worker, behaviour)
        worker._run_task(task, _Writer())

        # Seven consecutive failures would exhaust MAX_ATTEMPTS under the old rule; each
        # one advanced the file, so the budget must be refunded and the task must finish.
        self.assertEqual(len(calls), failures + 1)
        self.assertTrue(task.done)

    def test_no_progress_failures_still_capped_at_max_attempts(self) -> None:
        task = SegmentTask(idx=0, start=0, end=SIZE - 1)
        worker, _scheduler = self._make_worker(task)

        def behaviour(_task: SegmentTask, _call: int) -> None:
            raise TransientError("short body at offset 0")

        calls = self._install(worker, behaviour)
        with self.assertRaises(TransientError):
            worker._run_task(task, _Writer())
        self.assertEqual(len(calls), MAX_ATTEMPTS)

    def test_single_stream_progress_is_still_counted_as_no_progress(self) -> None:
        task = SegmentTask(idx=0, start=0, end=SIZE - 1)
        worker, scheduler = self._make_worker(task, single_stream=True)

        def behaviour(task: SegmentTask, _call: int) -> None:
            start = int(task.pos)
            advanced = min(start + 100, task.end)
            scheduler.update_progress(task, advanced)
            worker.stats.bytes_fetched += advanced - start
            raise TransientError("short body")

        calls = self._install(worker, behaviour)
        with self.assertRaises(TransientError):
            worker._run_task(task, _Writer())
        # A 200 stream re-reads from the start, so a partial body is not real progress.
        self.assertEqual(len(calls), MAX_ATTEMPTS)

    def test_reconnect_valve_bounds_a_one_byte_drip(self) -> None:
        task = SegmentTask(idx=0, start=0, end=SIZE - 1)
        worker, scheduler = self._make_worker(task)
        valve = 7

        def behaviour(task: SegmentTask, _call: int) -> None:
            scheduler.update_progress(task, min(int(task.pos) + 1, task.end))
            worker.stats.bytes_fetched += 1
            raise TransientError("short body")

        calls = self._install(worker, behaviour)
        with patch("amdownloader.engine.worker.MAX_TASK_RECONNECTS", valve):
            with self.assertRaisesRegex(TransientError, "gave up after"):
                worker._run_task(task, _Writer())
        self.assertEqual(len(calls), valve + 1)


if __name__ == "__main__":
    unittest.main()
