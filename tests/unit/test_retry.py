"""Retry policy: classification, Retry-After, full-jitter bounds, attempt cap."""

from __future__ import annotations

import datetime as dt
import random
import unittest

from amdownloader.engine.errors import (
    AuthError,
    PermanentError,
    RangeIgnored,
    RateLimited,
    ResourceChanged,
    ResponseMismatch,
    TransientError,
)
from amdownloader.engine.retry import (
    MAX_ATTEMPTS,
    PERMANENT,
    RATE_LIMITED,
    TRANSIENT,
    backoff_delay,
    can_retry,
    classify_exception,
    classify_status,
    compute_delay,
    parse_retry_after,
)


class ClassifyStatusTests(unittest.TestCase):
    def test_categories(self) -> None:
        self.assertEqual(classify_status(429), RATE_LIMITED)
        for status in (408, 425, 500, 502, 503, 504, 599):
            self.assertEqual(classify_status(status), TRANSIENT, status)
        for status in (400, 401, 403, 404, 405, 409, 410, 412, 416, 451, 409, 418):
            self.assertEqual(classify_status(status), PERMANENT, status)


class ClassifyExceptionTests(unittest.TestCase):
    def test_categories(self) -> None:
        self.assertEqual(classify_exception(RateLimited("x")), RATE_LIMITED)
        self.assertEqual(classify_exception(AuthError("x")), PERMANENT)
        self.assertEqual(classify_exception(PermanentError("x")), PERMANENT)
        self.assertEqual(classify_exception(ResponseMismatch("x")), TRANSIENT)
        self.assertEqual(classify_exception(TransientError("x")), TRANSIENT)
        self.assertEqual(classify_exception(TimeoutError("x")), TRANSIENT)
        self.assertEqual(classify_exception(ConnectionResetError("x")), TRANSIENT)
        self.assertEqual(classify_exception(OSError("x")), TRANSIENT)
        self.assertEqual(classify_exception(ValueError("x")), PERMANENT)

    def test_range_ignored_and_resource_changed_are_not_transient(self) -> None:
        # Both require the engine to restart the plan, not the worker to hammer the range.
        self.assertEqual(classify_exception(RangeIgnored("x")), PERMANENT)
        self.assertEqual(classify_exception(ResourceChanged("x")), PERMANENT)


class ParseRetryAfterTests(unittest.TestCase):
    def test_seconds(self) -> None:
        self.assertEqual(parse_retry_after("0"), 0.0)
        self.assertEqual(parse_retry_after("7"), 7.0)

    def test_http_date(self) -> None:
        now = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        value = "Thu, 01 Jan 2026 12:00:30 GMT"
        self.assertEqual(parse_retry_after(value, now=now), 30.0)

    def test_date_in_the_past_is_clamped_to_zero(self) -> None:
        now = dt.datetime(2026, 1, 1, 12, 1, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(parse_retry_after("Thu, 01 Jan 2026 12:00:00 GMT", now=now), 0.0)

    def test_malformed(self) -> None:
        for value in (None, "", "   ", "soon", "-5"):
            self.assertIsNone(parse_retry_after(value), value)


class BackoffTests(unittest.TestCase):
    def test_bounds_are_full_jitter(self) -> None:
        rng = random.Random(1234)
        for attempt in range(6):
            ceiling = min(30.0, 0.5 * (2 ** attempt))
            for _ in range(50):
                delay = backoff_delay(attempt, base=0.5, cap=30.0, rng=rng)
                self.assertGreaterEqual(delay, 0.0)
                self.assertLessEqual(delay, ceiling)

    def test_cap_applies(self) -> None:
        self.assertLessEqual(backoff_delay(50, base=1.0, cap=2.0, rng=random.Random(0)), 2.0)

    def test_invalid(self) -> None:
        with self.assertRaises(ValueError):
            backoff_delay(-1)
        with self.assertRaises(ValueError):
            backoff_delay(0, base=0)
        with self.assertRaises(ValueError):
            backoff_delay(0, cap=0)

    def test_retry_after_wins_over_jitter(self) -> None:
        self.assertEqual(compute_delay(3, retry_after=1.25), 1.25)
        self.assertEqual(compute_delay(3, retry_after=-4.0), 0.0)

    def test_can_retry_cap(self) -> None:
        self.assertTrue(can_retry(0))
        self.assertTrue(can_retry(MAX_ATTEMPTS - 1))
        self.assertFalse(can_retry(MAX_ATTEMPTS))


if __name__ == "__main__":
    unittest.main()
