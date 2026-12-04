"""Auto-tuning policy: connections follow measured throughput, bounded by the user's cap."""

from __future__ import annotations

import unittest

from amdownloader.engine.autotune import STARTING_CONNS, choose_workers


class ChooseWorkersTests(unittest.TestCase):
    def test_grows_while_at_the_best_speed(self) -> None:
        # Steady at the best seen: this is exactly when a growth experiment is allowed.
        self.assertEqual(choose_workers(current=8, cap=999, speed=100.0, best_speed=100.0), 16)
        self.assertEqual(choose_workers(current=4, cap=999, speed=100.0, best_speed=100.0), 8)

    def test_growth_is_gentle_above_sixteen(self) -> None:
        self.assertEqual(choose_workers(current=32, cap=999, speed=100.0, best_speed=100.0), 40)

    def test_never_exceeds_the_user_cap(self) -> None:
        self.assertEqual(choose_workers(current=8, cap=12, speed=100.0, best_speed=100.0), 12)
        self.assertEqual(choose_workers(current=12, cap=12, speed=100.0, best_speed=100.0), 12)
        self.assertLessEqual(choose_workers(current=1, cap=1, speed=9e9, best_speed=1.0), 1)

    def test_undoes_growth_that_did_not_pay(self) -> None:
        # Grew from 8 to 16, measured 1.00x: go back.
        self.assertEqual(choose_workers(current=16, cap=999, speed=100.0, best_speed=100.0,
                                        growth_gain=1.00), 8)

    def test_keeps_growth_that_paid(self) -> None:
        # Grew to 16, measured 1.05x: keep it and take the gentle step above 16.
        self.assertEqual(choose_workers(current=16, cap=999, speed=150.0, best_speed=100.0,
                                        growth_gain=1.05), 20)

    def test_collapses_on_a_severe_stall(self) -> None:
        self.assertEqual(choose_workers(current=32, cap=999, speed=40.0, best_speed=100.0), 16)

    def test_holds_in_the_middle_band(self) -> None:
        # 70% of best: not stalled enough to cut, not close enough to experiment.
        self.assertEqual(choose_workers(current=12, cap=999, speed=70.0, best_speed=100.0), 12)

    def test_rate_limit_halves_and_never_goes_below_one(self) -> None:
        self.assertEqual(choose_workers(current=32, cap=999, speed=0, best_speed=0,
                                        rate_limited=True), 16)
        self.assertEqual(choose_workers(current=1, cap=999, speed=0, best_speed=0,
                                        rate_limited=True), 1)

    def test_zero_speed_holds_rather_than_thrashing(self) -> None:
        self.assertEqual(choose_workers(current=8, cap=999, speed=0.0, best_speed=0.0), 8)

    def test_starting_point_is_sane(self) -> None:
        self.assertGreaterEqual(STARTING_CONNS, 2)
        self.assertLessEqual(STARTING_CONNS, 32)


if __name__ == "__main__":
    unittest.main()
