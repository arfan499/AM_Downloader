"""Pure segment-plan arithmetic.

Tasks use an inclusive ``[start, end]`` byte range and a ``pos`` cursor: the next byte to
write.  ``pos == end + 1`` means the task is finished.  Every function that changes a task
list keeps the coverage invariant: the union of ``[start, end]`` is always ``[0, size-1]``
with no gaps and no overlaps.

These functions have no I/O and no locking; the scheduler owns the lock.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

MIN_SEGMENT_BYTES = 2 * 1024 * 1024


@dataclass(slots=True)
class SegmentTask:
    """One byte range of a download."""

    idx: int
    start: int
    end: int
    pos: int | None = None
    done: bool = False
    claimed_by: str | None = None

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"invalid task range {self.start}-{self.end}")
        if self.pos is None:
            self.pos = self.start
        if not (self.start <= self.pos <= self.end + 1):
            raise ValueError(f"pos {self.pos} outside {self.start}..{self.end + 1}")

    @property
    def remaining(self) -> int:
        """Bytes still to fetch for this task (0 when done)."""
        if self.done:
            return 0
        return max(0, self.end - int(self.pos) + 1)

    @property
    def finished(self) -> bool:
        return self.done or int(self.pos) > self.end

    def clone(self) -> "SegmentTask":
        return replace(self)


def initial_tasks(size: int, conns: int) -> list[SegmentTask]:
    """Split ``[0, size)`` into at most *conns* balanced, gap-free tasks.

    The last task is clamped to ``size - 1``, so sizes that do not divide evenly lose no
    bytes and gain no phantom ones.  Fewer tasks than *conns* are produced when the file
    has fewer bytes than connections.
    """
    if size < 0:
        raise ValueError("size must be >= 0")
    if conns < 1:
        raise ValueError("conns must be >= 1")
    if size == 0:
        return []
    count = min(conns, size)
    base, remainder = divmod(size, count)
    tasks: list[SegmentTask] = []
    offset = 0
    for index in range(count):
        length = base + (1 if index < remainder else 0)
        end = offset + length - 1
        tasks.append(SegmentTask(idx=index, start=offset, end=end))
        offset = end + 1
    return tasks


def effective_connections(size: int, requested: int,
                          min_segment_bytes: int = MIN_SEGMENT_BYTES) -> int:
    """Clamp a requested connection count so no segment is smaller than the floor.

    ``min_segment_bytes`` is the plan's "amortise one handshake plus slow start" rule.
    The result is at least 1 and never more than *requested*.
    """
    if requested < 1:
        raise ValueError("requested must be >= 1")
    if min_segment_bytes <= 0:
        raise ValueError("min_segment_bytes must be > 0")
    if size <= 0:
        return 1
    by_size = max(1, size // min_segment_bytes)
    return max(1, min(requested, by_size))


def halve_largest(tasks: list[SegmentTask], claimer: str | None = None,
                  min_segment_bytes: int = MIN_SEGMENT_BYTES) -> SegmentTask | None:
    """Split the largest unfinished task's *remaining* range in half.

    The owner task keeps the first half (its ``end`` shrinks in place); the returned task
    is the new adjacent second half, not yet added to *tasks*.  Returns ``None`` when no
    task is large enough: halving is refused below ``2 * min_segment_bytes`` so the engine
    never creates segments too small to amortise a handshake.  Coverage is preserved.
    """
    if min_segment_bytes < 1:
        raise ValueError("min_segment_bytes must be >= 1")
    candidates = [task for task in tasks
                  if not task.finished and task.remaining >= 2 * min_segment_bytes]
    if not candidates:
        return None
    owner = max(candidates, key=lambda task: (task.remaining, -task.start))
    remaining = owner.remaining
    first = remaining // 2
    second = remaining - first
    if first <= 0 or second <= 0:  # pragma: no cover - guarded by remaining > 1
        return None
    new_start = int(owner.pos) + first
    new_end = owner.end
    owner.end = new_start - 1
    next_idx = max((task.idx for task in tasks), default=-1) + 1
    return SegmentTask(idx=next_idx, start=new_start, end=new_end, claimed_by=claimer)


def fold_back(tasks: list[SegmentTask], task: SegmentTask | None = None) -> list[SegmentTask]:
    """Remove one unclaimed task and give its bytes back to a contiguous neighbour.

    By default the most recently created (highest ``idx``) unclaimed, unfinished task is
    folded.  Coverage is unchanged.  Returns *tasks* for convenience.
    """
    if task is None:
        candidates = [t for t in tasks if not t.finished and t.claimed_by is None]
        if not candidates:
            return tasks
        task = max(candidates, key=lambda t: t.idx)
    if task not in tasks:
        raise ValueError("task is not part of the list")
    if task.claimed_by is not None and task is not None:
        raise ValueError("cannot fold a claimed task")

    ordered = sorted(tasks, key=lambda t: t.start)
    position = ordered.index(task)
    # A neighbour that a worker is actively streaming must NOT absorb these bytes: the
    # worker's in-flight response ends at the neighbour's *old* end, so growing that end
    # would make ``complete()`` advance ``pos`` past bytes it never fetched (a hole).  Only
    # an unclaimed neighbour is safe to extend.
    if position > 0 and ordered[position - 1].end + 1 == task.start:
        previous = ordered[position - 1]
        if previous.claimed_by is None:
            previous.end = task.end
            # Never leave a finished neighbour with silently un-fetched bytes: re-open it
            # so its remaining calculation includes the bytes we just gave back.
            if previous.pos > previous.end:
                previous.pos = task.start
            previous.done = False
            tasks.remove(task)
            return tasks
    if position + 1 < len(ordered) and task.end + 1 == ordered[position + 1].start:
        following = ordered[position + 1]
        if following.claimed_by is None and following.pos == following.start:
            following.start = task.start
            following.pos = task.start
            following.done = False
            tasks.remove(task)
            return tasks
    raise ValueError("unclaimed task has no unclaimed contiguous neighbour to fold into")


def coverage(tasks: list[SegmentTask]) -> list[tuple[int, int]]:
    """Return the sorted, merged, disjoint inclusive intervals covered by *tasks*."""
    if not tasks:
        return []
    merged: list[tuple[int, int]] = []
    for start, end in sorted((task.start, task.end) for task in tasks):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def covers_size(tasks: list[SegmentTask], size: int) -> bool:
    """True when *tasks* cover exactly ``[0, size-1]`` with no gaps or overlaps."""
    if size == 0:
        return not tasks
    return coverage(tasks) == [(0, size - 1)]


def verify_written(tasks: list[SegmentTask], size: int) -> bool:
    """The completion gate: every byte has actually been fetched to its ``end``.

    Coverage alone is not enough: a folded task whose bytes were abandoned still *looks*
    like full coverage.  This checks ``pos == end + 1`` for every task (and coverage).
    """
    if size == 0:
        return not tasks
    if not covers_size(tasks, size):
        return False
    return all(int(task.pos) == task.end + 1 for task in tasks)


def total_remaining(tasks: list[SegmentTask]) -> int:
    return sum(task.remaining for task in tasks)


def total_done(tasks: list[SegmentTask]) -> int:
    """Bytes of each task already fetched (``pos - start``), clamped into the range."""
    return sum(max(0, min(int(t.pos), t.end + 1) - t.start) for t in tasks)


__all__ = [
    "MIN_SEGMENT_BYTES",
    "SegmentTask",
    "coverage",
    "covers_size",
    "effective_connections",
    "fold_back",
    "halve_largest",
    "initial_tasks",
    "total_done",
    "total_remaining",
    "verify_written",
]
