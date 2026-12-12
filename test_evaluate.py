from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase

from evaluate import evaluate, learn
from force_model import WEIGHTS
from snapshots import SnapshotStore
from test_force import START, point


class BacktestTests(TestCase):
    def test_missing_outcomes_and_daily_isolation(self):
        with TemporaryDirectory() as root:
            store = SnapshotStore(root)
            for i in range(4):
                rows = [
                    point(
                        i,
                        10 + i,
                        price=[10, 12, 9, 11][i],
                        force_score=90,
                        confirmed=True,
                        eligible=True,
                        legacy_score=40,
                    )
                ]
                if not i:
                    rows.append(
                        point(
                            i,
                            11,
                            code="600002",
                            eligible=True,
                            confirmed=False,
                            force_score=40,
                            legacy_score=95,
                        )
                    )
                store.save(START + timedelta(minutes=i * 5), "em", "morning_live", rows, [])
            for src, at in [("tencent", START), ("em", START + timedelta(days=1))]:
                store.save(at, src, "morning_live", rows, [])
            result = evaluate(store, 15, 1)
            self.assertEqual(result["v2"]["observed"], 1)
            self.assertEqual(result["v2"]["flow_hit_pct"], 100)
            self.assertAlmostEqual(result["v2"]["mean_max_drawdown_pct"], 25)
            self.assertEqual(result["legacy"]["observed"], 0)
            self.assertIsNone(result["legacy"]["flow_hit_pct"])
            self.assertFalse(evaluate(store, 30, 1)["v2"]["observed"])

    def test_walk_forward_fit(self):
        self.assertIsNone(learn([]))
        samples = []
        for day in range(20):
            for i in range(20):
                features = [i / 20] + [0.5] * (len(WEIGHTS) - 1)
                samples.append((day, features, int(i >= 10)))
        weights = learn(samples)
        self.assertAlmostEqual(sum(weights), 1)
        self.assertEqual(len(weights), len(WEIGHTS))
        self.assertGreater(weights[0], 0.9)

    def test_delayed_entry_and_independent_signals(self):
        with TemporaryDirectory() as root:
            store = SnapshotStore(root)
            for i in range(5):
                at = START + timedelta(minutes=i * 5)
                row = point(
                    i,
                    10 + i,
                    price=1 if i == 0 else 10,
                    force_score=90,
                    confirmed=True,
                    eligible=True,
                    legacy_score=40,
                    model="v3",
                )
                store.save(
                    at,
                    "em",
                    "morning_live",
                    [row],
                    [row],
                    model="v3",
                    generated_at=(at + timedelta(seconds=90)).isoformat(),
                )
            r = evaluate(store, 15, 1)
            self.assertEqual(r["v3"]["observed"], 1)
            self.assertEqual(r["v3"]["mean_return_pct"], 0)
            self.assertEqual(r["events"]["confirmed"]["selected"], 1)
            self.assertIn("em", r["by_source"])

    def test_exit_event_and_missing_entry(self):
        with TemporaryDirectory() as root:
            store = SnapshotStore(root)
            for i in range(4):
                at = START + timedelta(minutes=5 * i)
                row = point(
                    i,
                    10 - i,
                    price=10 - i,
                    force_score=35,
                    confirmed=False,
                    eligible=True,
                    legacy_score=45,
                    exit_started=i == 0,
                    withdrawal=True,
                )
                store.save(
                    at,
                    "em",
                    "morning_live",
                    [row],
                    [],
                    model="v3",
                    generated_at=(at + timedelta(seconds=90)).isoformat(),
                )
            report = evaluate(store, 5, 1)
            self.assertEqual(report["exit_decline_pct"], 100)
            self.assertEqual(report["events"]["exit"]["selected"], 1)
            self.assertEqual(report["mean_minutes_to_one_pct_drop"], 5)
            self.assertEqual(report["fixed_v3"]["observed"], 2)
            self.assertEqual(report["without_strength"]["observed"], 2)
