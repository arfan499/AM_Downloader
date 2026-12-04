"""Auto-tuning policy: connections follow measured throughput, bounded by the user's cap."""

from __future__ import annotations

import unittest

from amdownloader.engine.autotune import STARTING_CONNS, choose_workers


class ChooseWorkersTests(unittest.TestCase):
    def test_grows_while_throughput_rises(self) -> None:
        # 10% faster than the best ever: doubling is justified.
        self.assertEqual(choose_workers(current=4, cap=999, speed=110.0, best_speed=100.0), 8)
        self.assertEqual(choose_workers(current=8, cap=999, speed=110.0, best_speed=100.0), 16)

    def test_growth_is_gentle_above_sixteen(self) -> None:
        self.assertEqual(choose_workers(current=32, cap=999, speed=200.0, best_speed=100.0), 40)

    def test_never_exceeds_the_user_cap(self) -> None:
        self.assertEqual(choose_workers(current=8, cap=12, speed=999.0, best_speed=1.0), 12)
        self.assertEqual(choose_workers(current=12, cap=12, speed=999.0, best_speed=1.0), 12)
        self.assertLessEqual(choose_workers(current=1, cap=1, speed=9e9, best_speed=1.0), 1)

    def test_shrinks_when_throughput_falls_well_below_best(self) -> None:
        self.assertEqual(choose_workers(current=32, cap=999, speed=50.0, best_speed=100.0), 16)

    def test_holds_when_change_is_within_noise(self) -> None:
        self.assertEqual(choose_workers(current=12, cap=999, speed=102.0, best_speed=100.0), 12)
        self.assertEqual(choose_workers(current=12, cap=999, speed=90.0, best_speed=100.0), 12)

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
