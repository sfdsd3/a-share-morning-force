import unittest
from test_force import point
from force_model import assess


def replay(*path):
    rows = []
    for i, (a, b) in enumerate(path):
        f = 100 / (100 + 20 * i)
        r = point(
            i,
            a + b,
            super_net=a * 1e6,
            big_net=b * 1e6,
            mid_net=(1 + i) * 1e6,
            small_net=-(1 + i + a + b) * 1e6,
            super_pct=a * f,
            big_pct=b * f,
            mid_pct=(1 + i) * f,
            small_pct=-(a + b + 1 + i) * f,
        )
        r.update(assess(r, rows, None, []))
        rows.append(r)
    return rows[-1]


class ForceV3(unittest.TestCase):
    def test_divergence(self):
        weak = replay((5, 10), (9, 9), (13, 8))
        good = replay((9, 6), (11, 7), (13, 8))
        self.assertFalse(weak["confirmed"])
        self.assertTrue(good["confirmed"])
        self.assertLess(weak["consistency"], good["consistency"])
        self.assertEqual(weak["big_10m"], -2e6)

    def test_strength(self):
        weak = replay((12.88, 7.88), (12.94, 7.94), (13, 8))
        good = replay((9, 6), (11, 7), (13, 8))
        self.assertGreater(good["strength"], weak["strength"] + 40)
        self.assertFalse(weak["confirmed"])

    def test_sticky_and_recovery(self):
        path = [(10, 10), (8, 8), (7.99, 7.99)]
        r = replay(*path)
        self.assertTrue(r["withdrawal"])
        self.assertLessEqual(r["acceleration"], 50)
        self.assertTrue(replay(*path, (9, 9))["withdrawal"])
        self.assertFalse(replay(*path, (9, 9), (10, 10))["withdrawal"])
        self.assertTrue(replay(*path, (8.1, 8.1), (8.2, 8.2))["withdrawal"])

    def test_concentration(self):
        self.assertGreater(
            replay((1, 1), (3, 3), (5, 5))["stability"], replay((1, 1), (4.9, 4.9), (5, 5))["stability"]
        )

    def test_missing_quote_does_not_cancel_exit(self):
        prev = replay((10, 10), (8, 8))
        current = point(3, 18)
        state = assess(current, [prev, None], None, [])
        self.assertTrue(state["withdrawal"])
        self.assertFalse(state["confirmed"])
        self.assertIsNone(state["net_5m"])

    def test_reversal_is_latched_across_interrupted_data(self):
        prev = replay((10, 10), (8, 8))
        invalid = point(2, 10, usable=False)
        state = assess(invalid, [prev], None, [])
        self.assertFalse(state["confirmed"])
        self.assertEqual(state["exit_low"], 16e6)

    def test_no_missing_or_invalid_split_confirmation(self):
        prev = replay((9, 6), (11, 7))
        for bad in (None, float("nan"), 10**12):
            row = point(2, 21, super_net=13e6, big_net=8e6, mid_net=bad, small_net=-24e6)
            result = assess(row, [prev], None, [])
            self.assertNotIn("direction_5m", result)
            self.assertFalse(result["confirmed"])
