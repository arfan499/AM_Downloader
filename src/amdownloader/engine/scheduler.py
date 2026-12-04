"""Thread-safe task scheduling: claim, progress, halving, dial-down, fold-back.

The scheduler owns the only mutable task list.  Workers call :meth:`acquire` to get a
:class:`SegmentTask` and report progress through :meth:`update_progress`; they never
touch SQLite and never mutate another worker's range except through the lock-protected
halving path.

The policy is deliberately small: no priority queue (all tasks are the same file), one
condition variable, and a per-host budget helper for the multi-download case.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable

from amdownloader.engine.segmenter import (
    MIN_SEGMENT_BYTES,
    SegmentTask,
    halve_largest,
    total_done,
    total_remaining,
    verify_written,
)


class HostBudget:
    """Connection budget per ``(scheme, host, port)`` across all downloads."""

    def __init__(self, cap: int) -> None:
        if cap < 1:
            raise ValueError("cap must be >= 1")
        self.cap = cap
        self._lock = threading.Lock()
        self._used: dict[tuple[str, str, int], int] = {}

    def try_acquire(self, host: tuple[str, str, int]) -> bool:
        with self._lock:
            used = self._used.get(host, 0)
            if used >= self.cap:
                return False
            self._used[host] = used + 1
            return True

    def release(self, host: tuple[str, str, int]) -> None:
        with self._lock:
            used = self._used.get(host, 0)
            if used <= 1:
                self._used.pop(host, None)
            else:
                self._used[host] = used - 1

    def used(self, host: tuple[str, str, int]) -> int:
        with self._lock:
            return self._used.get(host, 0)


class SegmentScheduler:
    """Hands out segment tasks and owns the dynamic-split policy."""

    def __init__(self, tasks: Iterable[SegmentTask], max_workers: int,
                 size: int | None = None,
                 min_segment_bytes: int = MIN_SEGMENT_BYTES,
                 idle_timeout: float = 2.0,
                 fold_after: float = 2.0) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self._cond = threading.Condition(threading.Lock())
        self.tasks: list[SegmentTask] = list(tasks)
        self.max_workers = max_workers
        self.allowed_workers = max_workers
        self.size = size
        self.min_segment_bytes = min_segment_bytes
        self.idle_timeout = idle_timeout
        self.fold_after = fold_after

        self.aborted = False
        self.error: BaseException | None = None
        self.dial_downs = 0
        self.completed = False
        self.started_at = time.monotonic()
        self._peak_active = 0
        self._active: set[int] = set()
        self._split_created_at: dict[int, float] = {}

    # -- worker API --------------------------------------------------------

    def acquire(self, worker_id: int, timeout: float | None = None) -> SegmentTask | None:
        """Return a task for *worker_id*, or ``None`` when it should retire.

        ``None`` means: aborted, dialled down away, or every byte is already claimed by
        another worker.  Once the download is complete every waiter is woken and retires.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                if self.aborted:
                    return None
                if self._all_done_locked():
                    self.completed = True
                    self._cond.notify_all()
                    return None
                if worker_id >= self.allowed_workers:
                    return None
                pending = self._next_pending_locked()
                if pending is not None:
                    return self._claim_locked(pending, worker_id)
                split = halve_largest(self.tasks, claimer=str(worker_id),
                                      min_segment_bytes=self.min_segment_bytes)
                if split is not None:
                    self.tasks.append(split)
                    self._split_created_at[split.idx] = time.monotonic()
                    return self._claim_locked(split, worker_id)
                remaining_wait = None if deadline is None else deadline - time.monotonic()
                if remaining_wait is not None and remaining_wait <= 0:
                    return None
                self._cond.wait(timeout=remaining_wait)

    def update_progress(self, task: SegmentTask, pos: int) -> None:
        with self._cond:
            task.pos = max(task.start, min(pos, task.end + 1))
            task.done = task.pos > task.end
            if task.done:
                self._active.discard(_worker_number(task.claimed_by))
            self._cond.notify_all()

    def complete(self, task: SegmentTask) -> None:
        with self._cond:
            task.pos = task.end + 1
            task.done = True
            self._active.discard(_worker_number(task.claimed_by))
            task.claimed_by = None
            self._cond.notify_all()

    def release(self, task: SegmentTask, pos: int | None = None) -> None:
        """Give an unfinished task back so another worker can continue it."""
        with self._cond:
            worker_number = _worker_number(task.claimed_by)
            if pos is not None:
                task.pos = max(task.start, min(pos, task.end + 1))
            task.done = task.pos > task.end
            task.claimed_by = None
            self._active.discard(worker_number)
            self._cond.notify_all()

    def note_rate_limit(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def expand(self, limit: int) -> None:
        """Raise (or lower) the number of workers allowed to hold segments.

        Used by the auto-tuner: raising it lets a freshly spawned worker claim work
        immediately, lowering it makes retiring workers exit on their next ``acquire``.
        """
        limit = max(1, int(limit))
        with self._cond:
            self.max_workers = limit
            self.allowed_workers = limit
            self._cond.notify_all()

    def dial_down(self, worker_id: int) -> bool:
        """Halve the allowed worker count; return ``True`` if *worker_id* must retire."""
        with self._cond:
            self.dial_downs += 1
            self.allowed_workers = max(1, self.allowed_workers // 2)
            self._cond.notify_all()
            return worker_id >= self.allowed_workers

    def abort(self, error: BaseException | None = None) -> None:
        with self._cond:
            if not self.aborted:
                self.aborted = True
                self.error = error
            self._cond.notify_all()

    # -- engine API --------------------------------------------------------

    def snapshot(self) -> list[SegmentTask]:
        with self._cond:
            return [task.clone() for task in self.tasks]

    def positions(self) -> dict[int, int]:
        with self._cond:
            return {task.idx: int(task.pos) for task in self.tasks}

    def downloaded(self) -> int:
        with self._cond:
            return total_done(self.tasks)

    def remaining(self) -> int:
        with self._cond:
            return total_remaining(self.tasks)

    def is_complete(self) -> bool:
        with self._cond:
            return self._all_done_locked()

    def is_verified(self) -> bool:
        """True only when every byte has actually been fetched (not just covered)."""
        with self._cond:
            if self.size is None:
                return self._all_done_locked()
            return verify_written(self.tasks, self.size)

    def fold_stale(self, now: float | None = None) -> int:
        """Fold split tasks that no worker claimed within ``fold_after`` seconds.

        Returns how many tasks were folded.  The neighbour is re-opened when needed, so
        no bytes are abandoned (the P0-1 invariant).
        """
        from amdownloader.engine.segmenter import fold_back  # local: avoid cycle clarity

        reference = time.monotonic() if now is None else now
        folded = 0
        with self._cond:
            for task in list(self.tasks):
                created = self._split_created_at.get(task.idx)
                if (created is not None and task.claimed_by is None and not task.finished
                        and reference - created >= self.fold_after):
                    try:
                        fold_back(self.tasks, task)
                    except ValueError:
                        # No contiguous neighbour able to take the bytes back; leave it.
                        self._split_created_at.pop(task.idx, None)
                        continue
                    self._split_created_at.pop(task.idx, None)
                    folded += 1
            if folded:
                self._cond.notify_all()
        return folded

    def active_workers(self) -> int:
        with self._cond:
            return len(self._active)

    def peak_workers(self) -> int:
        with self._cond:
            return self._peak_active

    # -- internals ---------------------------------------------------------

    def _all_done_locked(self) -> bool:
        return all(task.finished for task in self.tasks)

    def _next_pending_locked(self) -> SegmentTask | None:
        pending = [task for task in self.tasks if not task.finished and task.claimed_by is None]
        if not pending:
            return None
        return min(pending, key=lambda task: (task.idx, task.start))

    def _claim_locked(self, task: SegmentTask, worker_id: int) -> SegmentTask:
        task.claimed_by = str(worker_id)
        self._active.add(worker_id)
        self._peak_active = max(self._peak_active, len(self._active))
        # Keep any split-creation timestamp: a claimed task is skipped by ``fold_stale``
        # anyway, and the timestamp must survive a later ``release`` so the released split
        # can still be folded back instead of drifting as a permanently unclaimed slice.
        self._cond.notify_all()
        return task


def _worker_number(claimed_by: str | None) -> int:
    if claimed_by is None:
        return -1
    try:
        return int(claimed_by)
    except ValueError:
        return -1


__all__ = ["HostBudget", "SegmentScheduler"]
