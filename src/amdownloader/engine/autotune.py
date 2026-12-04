"""How many connections to use, decided from measured throughput.

The user sets a ceiling (up to 999). The engine starts modest and *tries* more connections
while throughput is at its best, then checks whether the extra connections actually bought
anything: if the speed did not rise, the growth is undone and the ceiling drops to the
level that was working.

That last part is the important one. A naive "grow only when throughput increases" rule can
never grow at all: on a steady server the speed never exceeds its own best, so the count
freezes at the starting value. Growth must be an experiment with a measured outcome.

Kept pure: a function of a few numbers, testable without a socket.
"""

from __future__ import annotations

#: Where an auto-tuned download starts. Low enough to be gentle, high enough to beat one stream.
STARTING_CONNS = 8
#: Growth is judged worthwhile if throughput rises by this much.
GROWTH_GAIN = 1.02
#: Only experiment with more connections when the current speed is near the best seen.
NEAR_BEST = 0.90
#: Collapse back when throughput falls this far below the best seen.
STALL_RATIO = 0.50
#: Above this, add connections in smaller steps: they get expensive.
GENTLE_STEP_ABOVE = 16


def choose_workers(current: int, cap: int, speed: float, best_speed: float,
                   rate_limited: bool = False,
                   growth_gain: float | None = None) -> int:
    """Return the connection count to aim for next.

    Args:
        current: connections in use right now.
        cap: the user's ceiling (1..999).
        speed: throughput over the last window, bytes/second.
        best_speed: best throughput seen so far, bytes/second.
        rate_limited: the host answered 429 since the last decision.
        growth_gain: if the last decision grew the count, ``speed / best_speed`` measured
            *before* that growth. Below :data:`GROWTH_GAIN` means the extra connections did
            not pay for themselves and the growth is undone.

    Growth and shrinkage are each bounded by one step, so a noisy sample cannot double the
    connection count.
    """
    cap = max(1, int(cap))
    current = max(1, min(int(current), cap))

    if rate_limited:
        return max(1, current // 2)

    if growth_gain is not None and growth_gain < GROWTH_GAIN:
        # The experiment failed: go back to what was working.
        return max(1, current // 2)

    if speed <= 0 or best_speed <= 0:
        return current
    if current >= cap:
        return cap

    if speed < best_speed * STALL_RATIO:
        return max(1, current // 2)

    if speed >= best_speed * NEAR_BEST:
        if current >= GENTLE_STEP_ABOVE:
            return min(cap, current + max(1, current // 4))
        return min(cap, current * 2)

    return current


__all__ = [
    "GENTLE_STEP_ABOVE",
    "GROWTH_GAIN",
    "NEAR_BEST",
    "STALL_RATIO",
    "STARTING_CONNS",
    "choose_workers",
]
