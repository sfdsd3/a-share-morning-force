from datetime import timedelta
import unittest

import pandas as pd

from monitor import slots, industries
from test_force import START


class MonitorTests(unittest.TestCase):
    def test_skip_missed_slots(self):
        self.assertEqual(next(slots(START)), START)
        self.assertEqual(next(slots(START+timedelta(seconds=70))), START+timedelta(minutes=5))
        self.assertFalse(list(slots(START+timedelta(hours=3))))
        self.assertFalse(list(slots(START+timedelta(days=1))))

    def test_sector_asof(self):
        data = pd.DataFrame({"股票代码":["000001"]*3, "行业代码":["110101","120102","990202"],
                             "计入日期":["2020-01-01","2021-01-01","2030-01-01"],
                             "更新日期":["2020-01-01","2021-01-01","2026-01-01"]})
        rows = industries(data, START.date())
        self.assertEqual(rows.iloc[0]["code"], "000001")
        self.assertEqual(rows.iloc[0]["sector"], "SW12")
    def test_offline_industry_refresh(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from monitor import refresh
        from morning_force import load_universe
        import contextlib
        import io
        with TemporaryDirectory() as folder:
            local = Path(folder)/"test.xlsx"
            path = Path(folder)/"map.csv"
            pd.DataFrame({"股票代码":["000001"], "行业代码":["110101"],
                          "计入日期":["2020-01-01"], "更新日期":["2020-01-01"]}).to_excel(local, index=False)
            with contextlib.redirect_stdout(io.StringIO()):
                refresh(path, local)
            self.assertEqual(load_universe(path)["000001"]["sector"], "SW11")
