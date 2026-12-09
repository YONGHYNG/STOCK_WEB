import tempfile
import unittest
from pathlib import Path

import pandas as pd

from backend.quant.features import load_features
from backend.quant.statistics import conditional_probability, log_returns, rolling_zscore
from backend.quant.storage import connect


class FeatureTests(unittest.TestCase):
    def test_point_in_time_features_and_candles_with_gaps(self):
        with tempfile.TemporaryDirectory() as temp, connect(Path(temp) / "market.db") as db:
            with db:
                db.executemany("INSERT INTO candles VALUES ('BTCUSDT','1m',?,?,?,?,?,?,?)", [
                    (i * 60_000, 100, 101, 99, 100, 2, 200) for i in range(44) if i != 40
                ])
                db.executemany("INSERT INTO tickers (symbol,timestamp,open_interest,funding_rate) VALUES "
                               "('BTCUSDT',?,?,?)", [(59_999, 10, -0.02), (60_000, 12, -0.01)])
                db.executemany("INSERT INTO fills VALUES ('BTCUSDT',?,?,?,100,?)",
                               [("a", 59_999, "buy", 2), ("b", 60_000, "sell", 1)])
                db.execute("INSERT INTO books VALUES ('BTCUSDT', 60000, '[]', '[]', 3, 1)")
            result = load_features(db, "BTCUSDT", "1m", 0, 43 * 60_000 + 1).set_index("timestamp")
            self.assertEqual(result.index.max(), 42 * 60_000)
            self.assertEqual(result.loc[0, "open_interest"], 10)
            self.assertTrue(pd.isna(result.loc[0, "order_book_imbalance"]))
            self.assertAlmostEqual(result.loc[60_000, "oi_change"], 0.2)
            self.assertAlmostEqual(result.loc[60_000, "funding_change"], 0.5)
            self.assertEqual(result.loc[60_000, "order_book_imbalance"], 0.5)
            self.assertEqual(result.loc[60_000, "cvd_observed_utc"], 1)
            self.assertTrue(pd.isna(result.loc[120_000, "cvd_observed_utc"]))
            self.assertEqual(result.loc[20 * 60_000, "rsi14"], 50)
            self.assertEqual(result.loc[20 * 60_000, "rvol20"], 1)
            self.assertEqual(result.loc[20 * 60_000, "vwap_utc"], 100)
            self.assertTrue(pd.isna(result.loc[41 * 60_000, "sma20"]))
            self.assertTrue(pd.isna(result.loc[41 * 60_000, "vwap_utc"]))
            self.assertTrue(load_features(db, "ETHUSDT", "1m", 0, 60_000).empty)

    def test_basic_statistics_preserve_missing_values(self):
        values = pd.Series([1.0, 2.0, None, 4.0])
        self.assertAlmostEqual(log_returns(values).iloc[1], 0.69314718056)
        self.assertTrue(pd.isna(log_returns(values).iloc[3]))
        self.assertEqual(rolling_zscore(values, 2).iloc[1], 1)
        event = pd.Series([True, False, pd.NA, True], dtype="boolean")
        condition = pd.Series([True, True, True, False], dtype="boolean")
        self.assertEqual(conditional_probability(event, condition), (0.5, 2))
