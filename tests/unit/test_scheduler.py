"""Scheduler and host-budget behaviour under the lock."""

from __future__ import annotations

import time
import unittest

from amdownloader.engine.scheduler import HostBudget, SegmentScheduler
from amdownloader.engine.segmenter import SegmentTask, initial_tasks


class HostBudgetTests(unittest.TestCase):
    def test_cap_and_release(self) -> None:
        budget = HostBudget(2)
        host = ("https", "example.com", 443)
        self.assertEqual(budget.used(host), 0)
        self.assertTrue(budget.try_acquire(host))
        self.assertTrue(budget.try_acquire(host))
        self.assertFalse(budget.try_acquire(host))
        self.assertEqual(budget.used(host), 2)
        budget.release(host)
        self.assertEqual(budget.used(host), 1)
        self.assertTrue(budget.try_acquire(host))
        budget.release(host)
        budget.release(host)
        self.assertEqual(budget.used(host), 0)

    def test_invalid_cap(self) -> None:
        with self.assertRaises(ValueError):
            HostBudget(0)


class SchedulerBasicsTests(unittest.TestCase):
    def make(self, size: int = 100, workers: int = 2, **kwargs: object) -> SegmentScheduler:
        return SegmentScheduler(initial_tasks(size, 1), max_workers=workers, size=size,
                                min_segment_bytes=1, idle_timeout=0.05, **kwargs)  # type: ignore[arg-type]

    def test_claim_complete_and_retire(self) -> None:
        scheduler = self.make(size=100, workers=1)
        task = scheduler.acquire(0)
        assert task is not None
        self.assertEqual((task.start, task.end), (0, 99))
        self.assertEqual(task.claimed_by, "0")
        self.assertEqual(scheduler.active_workers(), 1)

        scheduler.complete(task)
        self.assertTrue(task.done)
        self.assertEqual(task.pos, 100)
        self.assertEqual(scheduler.active_workers(), 0)

        self.assertIsNone(scheduler.acquire(0))
        self.assertTrue(scheduler.completed)
        self.assertTrue(scheduler.is_complete())
        self.assertTrue(scheduler.is_verified())

    def test_worker_id_at_or_above_allowed_retires(self) -> None:
        scheduler = self.make(size=100, workers=1)
        self.assertIsNotNone(scheduler.acquire(0))
        self.assertIsNone(scheduler.acquire(1))

    def test_update_progress_marks_done(self) -> None:
        scheduler = self.make(size=100, workers=1)
        task = scheduler.acquire(0)
        assert task is not None
        scheduler.update_progress(task, 40)
        self.assertEqual(task.pos, 40)
        self.assertFalse(task.done)
        self.assertEqual(scheduler.downloaded(), 40)
        scheduler.update_progress(task, 500)  # clamped to end + 1
        self.assertEqual(task.pos, 100)
        self.assertTrue(task.done)

    def test_release_returns_task_with_clamped_pos(self) -> None:
        scheduler = self.make(size=100, workers=1)
        task = scheduler.acquire(0)
        assert task is not None
        scheduler.release(task, 250)
        self.assertIsNone(task.claimed_by)
        self.assertEqual(task.pos, 100)
        self.assertTrue(task.done)
        self.assertEqual(scheduler.active_workers(), 0)

    def test_dial_down(self) -> None:
        scheduler = self.make(size=10_000, workers=4)
        self.assertFalse(scheduler.dial_down(0))
        self.assertEqual(scheduler.allowed_workers, 2)
        # A worker retires when ``worker_id >= allowed_workers``; after the second halving
        # only worker 0 remains, so worker 1 must retire.
        self.assertTrue(scheduler.dial_down(1))
        self.assertEqual(scheduler.allowed_workers, 1)
        self.assertTrue(scheduler.dial_down(1))
        self.assertEqual(scheduler.dial_downs, 3)

    def test_abort_unblocks_acquire(self) -> None:
        scheduler = self.make(size=100, workers=2)
        error = RuntimeError("boom")
        scheduler.abort(error)
        self.assertTrue(scheduler.aborted)
        self.assertIs(scheduler.error, error)
        self.assertIsNone(scheduler.acquire(0))

    def test_snapshot_is_a_copy(self) -> None:
        scheduler = self.make(size=100, workers=1)
        snapshot = scheduler.snapshot()
        snapshot[0].pos = 50
        self.assertEqual(scheduler.positions()[0], 0)

    def test_is_verified_rejects_coverage_without_bytes(self) -> None:
        task = SegmentTask(idx=0, start=0, end=99, pos=40)
        scheduler = SegmentScheduler([task], max_workers=1, size=100, min_segment_bytes=1)
        self.assertTrue(scheduler.is_complete() is False)
        self.assertFalse(scheduler.is_verified())


class DynamicSplitTests(unittest.TestCase):
    def test_second_worker_splits_the_claimed_range(self) -> None:
        scheduler = SegmentScheduler([SegmentTask(idx=0, start=0, end=99)],
                                     max_workers=2, size=100, min_segment_bytes=1,
                                     idle_timeout=0.05)
        first = scheduler.acquire(0)
        second = scheduler.acquire(1)
        assert first is not None and second is not None
        self.assertEqual((first.start, first.end), (0, 49))
        self.assertEqual((second.start, second.end), (50, 99))
        self.assertEqual(first.claimed_by, "0")
        self.assertEqual(second.claimed_by, "1")

    def test_fold_stale_folds_a_released_split_into_an_unclaimed_neighbour(self) -> None:
        scheduler = SegmentScheduler([SegmentTask(idx=0, start=0, end=99)],
                                     max_workers=2, size=100, min_segment_bytes=1,
                                     idle_timeout=0.05, fold_after=0.0)
        owner = scheduler.acquire(0)
        split = scheduler.acquire(1)
        assert owner is not None and split is not None
        scheduler.release(split)
        scheduler.release(owner)
        folded = scheduler.fold_stale(now=time.monotonic() + 1.0)
        self.assertEqual(folded, 1)
        self.assertEqual(len(scheduler.tasks), 1)
        merged = scheduler.tasks[0]
        self.assertEqual((merged.start, merged.end), (0, 99))
        self.assertIsNone(merged.claimed_by)

    def test_fold_stale_refuses_a_claimed_neighbour(self) -> None:
        scheduler = SegmentScheduler([SegmentTask(idx=0, start=0, end=99)],
                                     max_workers=2, size=100, min_segment_bytes=1,
                                     idle_timeout=0.05, fold_after=0.0)
        owner = scheduler.acquire(0)
        split = scheduler.acquire(1)
        assert owner is not None and split is not None
        scheduler.release(split)
        # Owner is still claimed, so folding into it would corrupt its in-flight range.
        folded = scheduler.fold_stale(now=time.monotonic() + 1.0)
        self.assertEqual(folded, 0)
        self.assertEqual(len(scheduler.tasks), 2)


if __name__ == "__main__":
    unittest.main()
