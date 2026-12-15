import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from backend.quant import aura
from backend.quant.storage import connect

STEP = 300_000


class ScoreTests(unittest.TestCase):
    def test_score_matches_paper_equation(self):
        # DOW example (paper section F): realized −0.0796, AURA −0.0644, base −0.0030, wrong sign scores zero.
        self.assertAlmostEqual(aura.score([-0.0644], [-0.0796])[0], 2 * 0.0644 / (0.0644 + 0.0796), places=6)
        self.assertAlmostEqual(aura.score([-0.0030], [-0.0796])[0], 2 * 0.0030 / (0.0030 + 0.0796), places=6)
        self.assertEqual(aura.score([0.01], [-0.02])[0], 0)
        self.assertEqual(aura.score([0.0], [0.02])[0], 0)
        self.assertAlmostEqual(aura.score([0.02], [0.02])[0], 1, places=6)

    def test_evaluate_decomposes_s_into_d_and_m(self):
        y = np.array([0.03, -0.02, 0.05, -0.04, 0.001])
        p = np.array([0.03, 0.01, 0.10, -0.01, 0.5])
        e = aura.evaluate(p, y)
        self.assertEqual(e["n"], 4)  # |y| < 0.5 sigma is not scored
        self.assertAlmostEqual(e["S"], e["D"] * e["M"] / 100, places=9)
        self.assertAlmostEqual(e["D"], 75)

    def test_split_leaves_label_gap(self):
        data = pd.DataFrame({"timestamp": np.arange(1000) * STEP, "y": 0.0})
        train, valid, test = aura.chronological_split(data, 12, STEP)
        self.assertLess(train.timestamp.max() + 12 * STEP, valid.timestamp.min())
        self.assertLess(valid.timestamp.max() + 12 * STEP, test.timestamp.min())


class TrainingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "quant.db"
        rng = np.random.default_rng(3)
        bars = 900
        with connect(self.path) as db, db:
            for symbol in ("BTCUSDT", "AUSDT", "BUSDT", "CUSDT"):
                close = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, bars)))
                for i, c in enumerate(close):
                    o = close[i - 1] if i else c
                    db.execute("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?,?)",
                               (symbol, "5m", i * STEP, o, max(o, c) * 1.001, min(o, c) * .999, c, 10, 10 * c))
        self.now = bars * STEP

    def tearDown(self):
        self.temp.cleanup()

    def test_train_save_forecast_and_resolve(self):
        with closing_db(self.path) as db:
            run = aura.train(db, self.now, horizons=(3, 6), days=3, minimum_turnover=0)
            self.assertIn(run.report["selected"], {c["kind"] for c in run.report["candidates"]})
            self.assertEqual(len(run.report["candidates"]), 10)
            self.assertIn(run.horizon, (3, 6))
            best = max(run.report["candidates"], key=lambda c: c["selection_score"])
            self.assertEqual((best["kind"], best["horizon"]), (run.forecaster.kind, run.horizon))
            run = aura.save(db, run, Path(self.temp.name) / "models")
            loaded = aura.load_latest(db)
            self.assertEqual((loaded.model_id, loaded.forecaster.kind), (run.model_id, run.forecaster.kind))
            forecasts = aura.forecast(db, loaded, ["AUSDT", "BUSDT"], self.now - 20 * STEP)
            self.assertEqual(set(forecasts), {"AUSDT", "BUSDT"})
            aura.record(db, loaded, forecasts)
            self.assertEqual(aura.resolve(db, self.now), 2)
            live = aura.live_report(db, 0)
            self.assertEqual((live["resolved"], live["pending"]), (2, 0))
            stored = db.execute("SELECT realized,score FROM quant_ml_predictions").fetchall()
            self.assertTrue(all(r is not None and 0 <= s <= 1 for r, s in stored))


def closing_db(path):
    from contextlib import closing
    return closing(sqlite3.connect(path))


if __name__ == "__main__":
    unittest.main()
