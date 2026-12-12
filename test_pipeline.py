import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import morning_force as app
from test_force import START, point
from snapshots import SnapshotStore


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_day(self, i, net, *args):
        at = START+timedelta(minutes=5*i)
        row = point(i, net)
        row["super_pct"] = row["big_pct"] = row["main_pct"]/2
        row["small_pct"] = -row["main_pct"]-1
        row.update(super_net=net*5e5, big_net=net*5e5, mid_net=row["turnover"]*.01,
                   small_net=-net*1e6-row["turnover"]*.01)
        frame = pd.DataFrame([row]).drop(columns=["turnover", "vwap", "volume_ratio"])
        spot = pd.DataFrame([{**row, "shares": row["turnover"]/9.9,
                              "spot_at": at.isoformat()}])
        with (patch.object(app, "OUTPUT_DIR", str(self.root)),
              patch.object(app, "now", return_value=at),
              patch.object(app, "fetch_em_fundflow", return_value=(frame, None)),
              patch.object(app, "fetch_sina_spot", return_value=spot),
              patch.object(app, "fetch_volume_ratio", return_value=({}, {})),
              patch.object(sys, "argv", ["morning_force.py", *args]),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(app.main(), 0)
        return json.loads(next(self.root.glob(f"*{at:%Y%m%d_%H%M}*.json")).read_text(encoding="utf8"))

    def test_reversal_after_falling_out_of_pool(self):
        a = self.run_day(0, 15)
        self.assertIsNone(a["top"][0]["persistence"])
        self.assertAlmostEqual(a["top"][0]["vwap"], 9.9)
        self.run_day(1, 16)
        self.assertTrue(self.run_day(2, 20)["top"][0]["confirmed"])
        self.run_day(3, 12)
        b = self.run_day(4, -1)
        self.assertEqual(b["top"], [])
        self.assertEqual(b["withdrawals"][0]["net_5m"], -13e6)
        self.assertTrue((self.root/"latest.html").exists())

    def test_proxy_isolation_and_strong_only(self):
        self.run_day(0, 15, "--proxy")
        b = self.run_day(1, 17)
        self.assertEqual(b["top"][0]["windows"], 0)
        self.assertEqual(self.run_day(2, 19, "--strong-only")["top"], [])

    def test_sources_days_and_rerun(self):
        store = SnapshotStore(self.root)
        for when, src in [(START, "em"), (START, "em"), (START, "tencent"),
                          (START-timedelta(days=1), "em"), (START+timedelta(hours=1), "em")]:
            store.save(when, src, "morning_live", [point(0, 15)], [])
        hist, prior = store.history(START+timedelta(minutes=5), "em", "morning_live")
        self.assertEqual(len(hist), 1)
        self.assertFalse(prior)
        self.assertEqual(len(store.history(START, "em", "morning_live")[1]["600001"]), 1)

    def test_first_report_is_0940(self):
        self.run_day(1, 14)
        self.run_day(2, 17)
        self.assertIn("09:40", self.run_day(5, 18)["comparison"]["previous_started_at"])

    def test_stale_spot_and_quote(self):
        late = (START + timedelta(minutes=3)).isoformat()
        row = point(0, 10, spot_at=late, tencent_quote_at=late)
        app.prepare_observation(row, START, {}, True)
        self.assertFalse(row["usable"])
        self.assertIsNone(row["volume_ratio"])

    def test_tencent_tracking_outside_prescreen(self):
        self.run_day(0, 15)
        at = START+timedelta(minutes=5)
        spot = pd.DataFrame([point(1, 11, spot_at=at.isoformat())])[
            ["code", "name", "price", "turnover", "chg_pct", "spot_at"]]
        with (patch.object(app, "OUTPUT_DIR", str(self.root)),
              patch.object(app, "now", return_value=at),
              patch.object(app, "fetch_ths_prescreen", return_value=(["600003"], [])),
              patch.object(app, "fetch_sina_spot", return_value=spot),
              patch.object(app, "_qq_one", return_value=dict(code="600001", main_net=11e6,
                    super_net=6e6, big_net=5e6, mid_net=0, small_net=-11e6, flow_at=at.isoformat())) as qq,
              patch.object(app, "fetch_volume_ratio", return_value=({}, {})),
              patch.object(sys, "argv", ["morning_force.py", "--source", "tencent"]),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(app.main(), 0)
            qq.assert_called_once_with("sh600001")
        report = json.loads((self.root/"top10_20261211_0940.json").read_text(encoding="utf8"))
        self.assertEqual(report["top"][0]["windows"], 0)

    def test_no_mixed_universes(self):
        self.run_day(1, 14)
        self.assertIsNone(self.run_day(5, 18, "--strong-only")["comparison"])

    def test_real_example(self):
        frame = pd.read_csv(next(Path("examples").glob("*.csv")), dtype={"code": str})
        frame = frame.drop(columns=["reason","rank","force_score"])
        rows, pool = app.score_snapshot(frame, START, "tencent", "proxy_full_day",
                                       SnapshotStore(self.root), {}, {})
        self.assertEqual(len(rows), 10)
        self.assertEqual(sum(r["structure"] == "超大单独强" for r in pool), 3)
        self.assertFalse(any(r["confirmed"] for r in rows))
        self.assertGreater(next(r["force_score"] for r in rows if r["code"] == "000692"),
                           next(r["force_score"] for r in rows if r["code"] == "600064"))
    def test_gap_resets_and_turnover_reversal(self):
        self.run_day(0, 15)
        self.run_day(1, 18)
        current = self.run_day(3, 8)["top"][0]
        self.assertFalse(current["withdrawal"])
        self.assertEqual(current["windows"], 0)

    def test_stale_source_and_invalid_splits(self):
        for kw in [dict(sina_time="09:30:00"), dict(big_pct=45), dict(estimated=True)]:
            r = point(0, 15, **kw)
            app.prepare_observation(r, START, {}, True)
            self.assertFalse(r["usable"])

    def test_missing_spot_can_only_rank_statically(self):
        with patch.object(app, "fetch_sina_spot", side_effect=TimeoutError):
            f, count = app.turnover_with_estimates(pd.DataFrame([point(0, 15)]), [])
        self.assertEqual(count, 1)
        rows, pool = app.score_snapshot(f, START, "em", "morning_live",
                                       SnapshotStore(self.root), {}, {})
        self.assertEqual(len(pool), 1)
        self.assertFalse(rows[0]["usable"])
        self.assertFalse(rows[0]["confirmed"])

    def test_repeated_tracking_when_stock_drops(self):
        store = SnapshotStore(self.root)
        first = point(0, 15)
        store.save(START, "tencent", "morning_live", [first], [first])
        store.save(START+timedelta(minutes=5), "tencent", "morning_live",
                   [point(1, 16)], [])
        self.assertIn("600001", store.watch(START+timedelta(minutes=10)))

    def test_em_amounts(self):
        fields = {"代码":"000001","名称":"测试","最新价":10,"今日涨跌幅":1}
        for name, amount in zip(["主力","超大单","大单","中单","小单"],[10,6,4,1,-11]):
            fields[f"今日{name}净流入-净额"]=amount*1e6
            fields[f"今日{name}净流入-净占比"]=amount
        with patch("akshare.stock_fund_flow_individual_rank_em",return_value=pd.DataFrame([fields])):
            frame, err = app.fetch_em_fundflow(retries=0)
        self.assertIsNone(err)
        self.assertEqual(frame.iloc[0]["super_net"],6e6)
        self.assertEqual(frame.iloc[0]["small_net"],-11e6)
