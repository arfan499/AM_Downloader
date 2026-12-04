"""Token-bucket rate limiting with an injectable clock.

The bucket is deliberately tiny and pure apart from ``clock.sleep``.  Capacity defaults
to 50 ms of traffic (the plan's burst rule) and callers pace with at least 2 ms sleeps
because Windows' timer granularity makes 1 ms sleeps cost ~1.65 ms.
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """Minimal clock interface so tests never touch real time."""

    def now(self) -> float:
        """Monotonic seconds."""
        ...

    def sleep(self, seconds: float) -> None:
        """Block for at least *seconds*."""
        ...


class RealClock:
    """Production clock."""

    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)


MIN_SLEEP = 0.002


class TokenBucket:
    """A byte bucket.

    ``rate`` is bytes per second; ``rate <= 0`` disables limiting.  ``burst`` is the
    bucket capacity in bytes; by default 50 ms worth of traffic, at least one byte.
    """

    def __init__(self, rate: float, burst: float | None = None,
                 clock: Clock | None = None) -> None:
        if rate < 0:
            raise ValueError("rate must be >= 0")
        if burst is not None and burst <= 0:
            raise ValueError("burst must be > 0")
        self.rate = float(rate)
        self.clock: Clock = clock or RealClock()
        self.capacity = float(burst) if burst is not None else max(1.0, self.rate * 0.05)
        self._tokens = self.capacity
        self._last = self.clock.now()

    @property
    def unlimited(self) -> bool:
        return self.rate <= 0

    def _refill(self) -> None:
        now = self.clock.now()
        elapsed = now - self._last
        if elapsed > 0:
            self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
            self._last = now

    def try_acquire(self, amount: float) -> bool:
        """Take *amount* tokens without blocking; return whether it succeeded."""
        if amount < 0:
            raise ValueError("amount must be >= 0")
        if self.unlimited:
            return True
        self._refill()
        if self._tokens + 1e-9 >= amount:
            self._tokens -= amount
            return True
        return False

    def acquire(self, amount: float, block: bool = True) -> float:
        """Take *amount* tokens, sleeping when needed.  Returns seconds slept.

        With ``block=False`` a shortfall returns ``-1.0`` and consumes nothing.
        Amounts larger than the bucket capacity are consumed in capacity-sized steps so
        the burst ceiling still applies; a naive single request for more than the capacity
        can never be satisfied and would spin forever.
        """
        if amount < 0:
            raise ValueError("amount must be >= 0")
        if self.unlimited or amount == 0:
            return 0.0
        slept = 0.0
        remaining = amount
        while remaining > 0:
            chunk = min(remaining, self.capacity)
            while not self.try_acquire(chunk):
                if not block:
                    return -1.0
                self._refill()
                deficit = chunk - self._tokens
                self._tokens = 0.0
                wait = max(MIN_SLEEP, deficit / self.rate)
                self.clock.sleep(wait)
                slept += wait
            remaining -= chunk
        return slept


__all__ = ["Clock", "MIN_SLEEP", "RealClock", "TokenBucket"]
