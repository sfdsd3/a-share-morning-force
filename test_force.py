import unittest
from datetime import datetime, timedelta, timezone

from force_model import direction, dynamics, assess, peers

START = datetime(2026, 12, 11, 9, 35, tzinfo=timezone(timedelta(hours=8)))


def point(i, net, **kw):
    row = dict(code="600001", name="测试", main_net=net * 1e6,
               turnover=(100 + 20*i)*1e6, main_pct=100*net/(100+20*i),
               super_pct=8, big_pct=7, mid_pct=1, small_pct=-16,
               price=10, chg_pct=2, volume_ratio=2, vwap=9.9,
               flow_at=(START + timedelta(minutes=5*i)).isoformat(),
               quality="采集时间", usable=True)
    return {**row, **kw}


def series(*nets):
    rows = [point(i, n) for i, n in enumerate(nets)]
    return dynamics(rows[-1], rows[:-1])


class ModelTests(unittest.TestCase):
    def test_balance_and_noise(self):
        self.assertGreater(direction(10, 10, 2)[0], direction(19, 1, 2)[0])
        self.assertGreater(direction(10, 10, 0)[0], direction(25, -5, 0)[0])
        self.assertEqual(direction(8, 7, .009)[1], "大资金共振")
        self.assertEqual(direction(8, 7, 1)[1], "多层资金共振")
        self.assertEqual(direction(8, -2, -3)[1], "超大单独强")

    def test_increment(self):
        s = series(10, 12, 16)
        self.assertEqual(s["net_5m"], 4e6)
        self.assertEqual(s["net_10m"], 6e6)
        self.assertEqual(s["interval_pct"], 20)
        self.assertEqual(s["streak"], 2)
        self.assertEqual(s["trend"], "加速流入")
        self.assertGreater(s["persistence"], series(10, 7, 8)["persistence"])

    def test_exit_and_noise(self):
        for data in [(15, 12, 10), (10, -1), (10, 7)]:
            self.assertTrue(series(*data)["withdrawal"])
        self.assertFalse(series(10, 9.99)["withdrawal"])
        self.assertFalse(series(10, 8, 9)["withdrawal"])
        self.assertEqual(series(10, 12, 9)["drawdown_pct"], 25)
        self.assertEqual(series(10, 15, 16)["trend"], "增速放缓")

    def test_missing_and_invalid(self):
        for prev in [[], [point(0, 10, usable=False)], [point(0, 10, turnover=121e6)],
                     [point(-2, 10)], [point(1, 10)], [point(0, 60)]]:
            s = dynamics(point(1, 12), prev)
            self.assertIsNone(s["persistence"])
            self.assertFalse(s["withdrawal"])

    def test_risk_independent(self):
        a = assess(point(0, 15), [], None, [])
        b = assess(point(0, 15, chg_pct=10), [], None, [])
        self.assertEqual(a["force_score"], b["force_score"])
        self.assertNotEqual(a["risk"], b["risk"])
        self.assertFalse(a["confirmed"])

    def test_peers_exclude_self_and_negative_peers_count(self):
        rows = [point(0, n, code=str(i), sector="甲") for i, n in enumerate([10, -5, -5, -5])]
        self.assertEqual(peers(rows)["0"]["peer_positive_pct"], 0)
        self.assertNotIn("0", peers(rows[:3]))
