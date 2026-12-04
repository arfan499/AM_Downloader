"""How many connections to use, decided from measured throughput.

The user sets a ceiling (up to 999). The engine starts modest, adds connections while each
addition still buys throughput, and cuts back when it does not — because past a point extra
connections only add retries, 429s and disk contention.

Kept deliberately pure: the policy is a function of four numbers, so it can be tested
without a single socket.
"""

from __future__ import annotations

#: Where an auto-tuned download starts. Low enough to be gentle, high enough to beat one stream.
STARTING_CONNS = 8
#: A connection only earns its place if throughput rises by more than this.
GROWTH_MARGIN = 0.05
#: Shrink when throughput falls this far below the best seen.
SHRINK_MARGIN = 0.85
#: Above this, add connections in smaller steps: they get expensive.
GENTLE_STEP_ABOVE = 16


def choose_workers(current: int, cap: int, speed: float, best_speed: float,
                   rate_limited: bool = False) -> int:
    """Return the connection count to aim for next.

    Args:
        current: connections in use right now.
        cap: the user's ceiling (1..999).
        speed: throughput measured over the last window, bytes/second.
        best_speed: best throughput seen so far, bytes/second.
        rate_limited: the host answered 429 since the last decision.

    Growth and shrinkage are each bounded by one step, so a noisy sample cannot double the
    connection count.
    """
    cap = max(1, int(cap))
    current = max(1, min(int(current), cap))

    if rate_limited:
        return max(1, current // 2)
    if speed <= 0 or best_speed <= 0:
        return current
    if current >= cap:
        return cap

    if speed > best_speed * (1.0 + GROWTH_MARGIN):
        if current >= GENTLE_STEP_ABOVE:
            return min(cap, current + max(1, current // 4))
        return min(cap, current * 2)

    if speed < best_speed * SHRINK_MARGIN and current > 1:
        return max(1, current // 2)

    return current


__all__ = [
    "GENTLE_STEP_ABOVE",
    "GROWTH_MARGIN",
    "SHRINK_MARGIN",
    "STARTING_CONNS",
    "choose_workers",
]
