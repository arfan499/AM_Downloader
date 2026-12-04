"""Token bucket with an injected clock; no real sleeps."""

from __future__ import annotations

import unittest

from amdownloader.engine.ratelimit import MIN_SLEEP, TokenBucket


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.value += seconds


class TokenBucketTests(unittest.TestCase):
    def test_unlimited_never_sleeps(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(0, clock=clock)
        self.assertTrue(bucket.unlimited)
        self.assertEqual(bucket.acquire(10 ** 9), 0.0)
        self.assertEqual(clock.sleeps, [])

    def test_burst_is_available_without_sleeping(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1000, burst=100, clock=clock)
        self.assertEqual(bucket.acquire(60), 0.0)
        self.assertEqual(bucket.acquire(40), 0.0)
        self.assertEqual(clock.sleeps, [])

    def test_refill_paces_the_rest(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1000, burst=100, clock=clock)
        bucket.acquire(100)
        slept = bucket.acquire(50)
        self.assertAlmostEqual(slept, 0.05, places=6)
        self.assertEqual(clock.sleeps, [0.05])

    def test_try_acquire_does_not_consume_on_failure(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1000, burst=100, clock=clock)
        self.assertTrue(bucket.try_acquire(100))
        self.assertFalse(bucket.try_acquire(1))
        clock.value += 0.001  # one byte's worth
        self.assertTrue(bucket.try_acquire(1))

    def test_non_blocking_shortfall_returns_minus_one(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1000, burst=10, clock=clock)
        self.assertEqual(bucket.acquire(50, block=False), -1.0)
        self.assertEqual(clock.sleeps, [])

    def test_amount_larger_than_capacity_loops_in_steps(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1000, burst=100, clock=clock)
        slept = bucket.acquire(250)
        self.assertGreater(slept, 0.0)
        # 250 bytes at 1000 B/s with a 100-byte bucket needs at least 0.15 s of waiting.
        self.assertGreaterEqual(slept + 1e-9, 0.15)
        self.assertLessEqual(bucket._tokens, bucket.capacity)  # type: ignore[attr-defined]

    def test_min_sleep_floor(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1_000_000, burst=1, clock=clock)
        bucket.acquire(1)
        bucket.acquire(1)
        self.assertGreaterEqual(clock.sleeps[-1], MIN_SLEEP)

    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            TokenBucket(-1)
        with self.assertRaises(ValueError):
            TokenBucket(10, burst=0)
        bucket = TokenBucket(10)
        with self.assertRaises(ValueError):
            bucket.acquire(-1)
        with self.assertRaises(ValueError):
            bucket.try_acquire(-1)

    def test_zero_amount_is_free(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(10, clock=clock)
        self.assertEqual(bucket.acquire(0), 0.0)


if __name__ == "__main__":
    unittest.main()
