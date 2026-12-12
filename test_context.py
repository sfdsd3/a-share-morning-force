from tempfile import TemporaryDirectory
from unittest import TestCase
from datetime import timedelta
import pandas as pd
from test_force import START, point
from snapshots import SnapshotStore
from market import summary, calendar_open


class ContextTests(TestCase):
    def test_calendar(self):
        days = [START.date(), (START+timedelta(days=4)).date()]
        self.assertTrue(calendar_open(days, START.date()))
        self.assertFalse(calendar_open(days, (START+timedelta(days=3)).date()))
        self.assertIsNone(calendar_open(days, (START+timedelta(days=5)).date()))

    def test_unbiased_breadth(self):
        rows = [point(0, 10, code="600001"), point(0,-5, code="600002",chg_pct=-1)]
        data = summary(pd.DataFrame(rows), {"600001":{"sector":"甲"}, "600002":{"sector":"甲"}})
        self.assertEqual(data["up_pct"],50)
        self.assertEqual(data["sectors"][0]["count"],2)

    def test_panel(self):
        with TemporaryDirectory() as root:
            store=SnapshotStore(root)
            store.save(START,"tencent","morning_live",[point(0,10)],[])
            self.assertIn("600001",store.panel(START+timedelta(minutes=40),"tencent"))
            self.assertFalse(store.panel(START+timedelta(days=1),"tencent"))
