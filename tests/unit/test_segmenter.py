"""Pure segment arithmetic: coverage, halving, fold-back, the completion gate."""

from __future__ import annotations

import unittest

from amdownloader.engine.segmenter import (
    MIN_SEGMENT_BYTES,
    SegmentTask,
    coverage,
    covers_size,
    effective_connections,
    fold_back,
    halve_largest,
    initial_tasks,
    total_done,
    total_remaining,
    verify_written,
)


class InitialTasksTests(unittest.TestCase):
    def test_sizes_and_connection_counts_always_cover_the_file(self) -> None:
        for size in (0, 1, 2, 7, 100, 4096, 1_000_003):
            for conns in (1, 2, 3, 8, 64):
                tasks = initial_tasks(size, conns)
                self.assertEqual(covers_size(tasks, size), True, (size, conns))
                self.assertLessEqual(len(tasks), max(1, conns))
                if size:
                    self.assertEqual(sum(t.end - t.start + 1 for t in tasks), size)
                    self.assertEqual(tasks[0].start, 0)
                    self.assertEqual(tasks[-1].end, size - 1)
                else:
                    self.assertEqual(tasks, [])

    def test_tasks_are_gap_free_and_non_overlapping(self) -> None:
        tasks = initial_tasks(1_000_003, 7)
        for previous, following in zip(tasks, tasks[1:]):
            self.assertEqual(previous.end + 1, following.start)
        self.assertEqual([t.idx for t in tasks], list(range(len(tasks))))

    def test_fewer_tasks_than_connections_when_file_is_tiny(self) -> None:
        self.assertEqual(len(initial_tasks(3, 16)), 3)

    def test_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            initial_tasks(-1, 4)
        with self.assertRaises(ValueError):
            initial_tasks(10, 0)


class EffectiveConnectionsTests(unittest.TestCase):
    def test_floor_respected(self) -> None:
        self.assertEqual(effective_connections(0, 8), 1)
        self.assertEqual(effective_connections(1, 8), 1)
        self.assertEqual(effective_connections(2 * MIN_SEGMENT_BYTES - 1, 8), 1)
        self.assertEqual(effective_connections(2 * MIN_SEGMENT_BYTES, 8), 2)
        self.assertEqual(effective_connections(100 * MIN_SEGMENT_BYTES, 8), 8)

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            effective_connections(10, 0)
        with self.assertRaises(ValueError):
            effective_connections(10, 4, min_segment_bytes=0)


class HalveLargestTests(unittest.TestCase):
    def test_split_preserves_coverage_and_remaining(self) -> None:
        tasks = initial_tasks(8 * 1024 * 1024, 1)
        before = total_remaining(tasks)
        split = halve_largest(tasks, min_segment_bytes=1)
        self.assertIsNotNone(split)
        assert split is not None
        tasks.append(split)
        self.assertEqual(covers_size(tasks, 8 * 1024 * 1024), True)
        self.assertEqual(total_remaining(tasks), before)
        self.assertEqual(split.start, tasks[0].end + 1)

    def test_refuses_below_twice_the_floor(self) -> None:
        task = SegmentTask(idx=0, start=0, end=2 * MIN_SEGMENT_BYTES - 2)
        self.assertIsNone(halve_largest([task], min_segment_bytes=MIN_SEGMENT_BYTES))

    def test_allows_exactly_twice_the_floor(self) -> None:
        task = SegmentTask(idx=0, start=0, end=2 * MIN_SEGMENT_BYTES - 1)
        split = halve_largest([task], min_segment_bytes=MIN_SEGMENT_BYTES)
        self.assertIsNotNone(split)
        assert split is not None
        self.assertEqual(task.end - task.start + 1, MIN_SEGMENT_BYTES)
        self.assertEqual(split.end - split.start + 1, MIN_SEGMENT_BYTES)

    def test_split_uses_remaining_not_full_range(self) -> None:
        task = SegmentTask(idx=0, start=0, end=99, pos=50)
        split = halve_largest([task], min_segment_bytes=1)
        assert split is not None
        self.assertEqual(split.start, 75)
        self.assertEqual(split.end, 99)
        self.assertEqual(task.end, 74)
        self.assertEqual(task.remaining, 25)
        self.assertEqual(split.remaining, 25)

    def test_no_candidates(self) -> None:
        done = SegmentTask(idx=0, start=0, end=9, pos=10, done=True)
        self.assertIsNone(halve_largest([done], min_segment_bytes=1))

    def test_invalid_floor(self) -> None:
        with self.assertRaises(ValueError):
            halve_largest([SegmentTask(idx=0, start=0, end=99)], min_segment_bytes=0)


class FoldBackTests(unittest.TestCase):
    def test_folds_into_an_unfinished_neighbour(self) -> None:
        owner = SegmentTask(idx=0, start=0, end=49, pos=10)
        split = SegmentTask(idx=1, start=50, end=99)
        tasks = [owner, split]
        fold_back(tasks, split)
        self.assertEqual(tasks, [owner])
        self.assertEqual(owner.end, 99)
        self.assertEqual(owner.pos, 10)
        self.assertEqual(coverage(tasks), [(0, 99)])

    def test_folds_into_a_finished_neighbour_without_abandoning_bytes(self) -> None:
        owner = SegmentTask(idx=0, start=0, end=49, pos=50, done=True)
        split = SegmentTask(idx=1, start=50, end=99)
        tasks = [owner, split]
        fold_back(tasks, split)
        self.assertEqual(tasks, [owner])
        self.assertEqual(owner.end, 99)
        self.assertEqual(owner.done, False)
        self.assertEqual(owner.pos, 50)
        self.assertEqual(owner.remaining, 50)
        # Coverage looks complete, but the bytes were never fetched: the gate must say no.
        self.assertTrue(covers_size(tasks, 100))
        self.assertFalse(verify_written(tasks, 100))

    def test_refuses_claimed_task(self) -> None:
        owner = SegmentTask(idx=0, start=0, end=49)
        split = SegmentTask(idx=1, start=50, end=99, claimed_by="3")
        with self.assertRaises(ValueError):
            fold_back([owner, split], split)

    def test_refuses_claimed_neighbour(self) -> None:
        # Folding into a worker's in-flight range would make its ``complete()`` advance
        # ``pos`` past bytes it never read, leaving a hole of zeros.
        owner = SegmentTask(idx=0, start=0, end=49, claimed_by="0")
        split = SegmentTask(idx=1, start=50, end=99)
        with self.assertRaises(ValueError):
            fold_back([owner, split], split)

    def test_refuses_isolated_task(self) -> None:
        task = SegmentTask(idx=0, start=0, end=99)
        with self.assertRaises(ValueError):
            fold_back([task], task)

    def test_refuses_unknown_task(self) -> None:
        other = SegmentTask(idx=5, start=100, end=199)
        with self.assertRaises(ValueError):
            fold_back([SegmentTask(idx=0, start=0, end=99)], other)

    def test_default_choice_is_highest_unclaimed_idx(self) -> None:
        owner = SegmentTask(idx=0, start=0, end=49)
        split = SegmentTask(idx=1, start=50, end=99)
        tasks = [owner, split]
        fold_back(tasks)
        self.assertEqual(tasks, [owner])
        self.assertEqual(owner.end, 99)


class CompletionGateTests(unittest.TestCase):
    def test_verify_written_requires_pos_past_every_end(self) -> None:
        tasks = [SegmentTask(idx=0, start=0, end=9, pos=10),
                 SegmentTask(idx=1, start=10, end=19, pos=20)]
        self.assertTrue(verify_written(tasks, 20))

    def test_verify_written_rejects_a_covered_but_unfetched_range(self) -> None:
        tasks = [SegmentTask(idx=0, start=0, end=19, pos=10)]
        self.assertTrue(covers_size(tasks, 20))
        self.assertFalse(verify_written(tasks, 20))

    def test_verify_written_rejects_a_gap(self) -> None:
        tasks = [SegmentTask(idx=0, start=0, end=4, pos=5),
                 SegmentTask(idx=1, start=6, end=9, pos=10)]
        self.assertFalse(verify_written(tasks, 10))

    def test_zero_size(self) -> None:
        self.assertTrue(verify_written([], 0))
        self.assertFalse(verify_written([SegmentTask(idx=0, start=0, end=0)], 0))

    def test_total_done_is_clamped(self) -> None:
        tasks = [SegmentTask(idx=0, start=10, end=19, pos=15),
                 SegmentTask(idx=1, start=20, end=29, pos=30, done=True)]
        self.assertEqual(total_done(tasks), 5 + 10)
        self.assertEqual(total_remaining(tasks), 5)


if __name__ == "__main__":
    unittest.main()
