import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import akshare as ak
import morning_force as app
import monitor


class SourceTests(unittest.TestCase):
    def test_rate_limit_stops_retries_and_survives_next_run(self):
        with tempfile.TemporaryDirectory() as root, patch.object(app, "OUTPUT_DIR", root), \
             patch.object(ak, "stock_fund_flow_individual_rank_em", side_effect=ak.RateLimitError("blocked")) as api, \
             patch.object(app.time, "sleep") as wait:
            self.assertIsNone(app.fetch_em_fundflow()[0])
            self.assertIsNone(app.fetch_em_fundflow()[0])
            api.assert_called_once()
            wait.assert_not_called()
            with patch.object(app.time, "time", return_value=9999999999):
                app.fetch_em_fundflow()
            self.assertEqual(api.call_count, 2)

    def test_invalid_response_keeps_cache(self):
        with tempfile.TemporaryDirectory() as root, patch.object(monitor, "download_sw", return_value=b"<html>fail"):
            path = Path(root)/"industries.csv"
            path.write_bytes(b"existing")
            with self.assertRaises(ValueError):
                monitor.refresh(path)
            self.assertEqual(path.read_bytes(), b"existing")
