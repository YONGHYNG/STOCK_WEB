import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from backend.quant.backtest import Settings
from backend.quant.features import CANDLE_COLUMNS, candle_window, market_observations
from backend.quant.funnel import Funnel, PipelineSettings, held_ranking
from backend.quant.paper import cycle, initialize, report
from backend.quant.pipeline import refresh_candles
from backend.quant.scanner import scan
from backend.quant.storage import connect, persist_tickers


class FunnelTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = self.enterContext(connect(Path(root) / "test.db"))
        self.now = 1_800_000_000_000
        self.quotes = []
        step = 300_000
        with self.db:
            for index in range(12):
                symbol = f"TEST{index}USDT"
                self.db.execute("INSERT INTO contracts VALUES (?,'normal',1,?,?,NULL,'{}')",(symbol,self.now,self.now))
                self.quotes.append((symbol,self.now,100,10_000_000-index,0,99.98,100.02,4,20,20,0,0))
                if index == 11:
                    continue
                self.db.executemany("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?,?)",(
                    (symbol,"5m",self.now-(120-i)*step,close,close+.2,close-.2,close,100,100*close)
                    for i in range(120) if (close := 100+i*(.08 if index%2 else -.08))
                ))
        persist_tickers(self.db,self.quotes)

    def test_caps_no_rule_direction_change_and_cached_repeat(self):
        opts = PipelineSettings(first_limit=8,second_limit=4,precision_limit=2)
        old = {row["symbol"]:row["direction"] for row in scan(self.db,self.now)}
        engine = Funnel()
        def run():
            return engine.scan(self.db,self.quotes,{},self.now,opts,timeframe="5m",strategy="momentum",settings=Settings())
        rows = run()
        self.assertEqual((engine.stats["market"],engine.stats["first"],engine.stats["second"],engine.stats["precision"]),
                         (12,8,4,2))
        self.assertEqual(engine.stats["tradable"],2)
        self.assertTrue(all(old[r["symbol"]]==r["direction"] for r in rows if r["direction"]!="WAIT"))
        with patch("backend.quant.funnel.calculate_candle_window", side_effect=AssertionError("Repeated indicator calculation")):
            self.assertEqual(run(),rows)

    def test_dwell_and_hard_filter(self):
        self.assertEqual(held_ranking(["B","C"],{"A":1000},1,5000,30_000,retain_if={"A","B"}),{"A":1000})
        self.assertEqual(held_ranking(["B","C"],{"A":1000},1,5000,30_000),{"B":5000})
        self.assertEqual(held_ranking(["B","C"],{"A":1000},1,40_000,30_000,retain_if={"A","B"}),{"B":40_000})

    def test_missing_history_and_held_symbol_are_separate(self):
        opts = PipelineSettings(first_limit=1,second_limit=1,precision_limit=1)
        quotes = [(*q[:3],99_000_000,*q[4:]) if q[0]=="TEST11USDT" else q for q in self.quotes]
        held = {"TEST3USDT":{"strategy":"momentum"}}
        rows = Funnel().scan(self.db,quotes,held,self.now,opts,timeframe="5m",strategy="momentum",settings=Settings())
        by_symbol = {row["symbol"]:row for row in rows}
        self.assertEqual(by_symbol["TEST11USDT"]["direction"],"WAIT")
        self.assertEqual(by_symbol["TEST3USDT"]["direction"],"WAIT")
        self.assertEqual(by_symbol["TEST3USDT"]["management_direction"],"LONG")

    def test_refresh_uses_no_api_for_current_complete_candidate(self):
        with patch("backend.quant.pipeline.sync_candles") as fetch:
            self.assertTrue(refresh_candles(self.db,object(),"TEST0USDT","5m",self.now,100))
            fetch.assert_not_called()

    def test_incremental_bar_matches_batch_indicators(self):
        engine = Funnel()
        engine.technical(self.db,"TEST0USDT","5m",self.now,96)
        with self.db:
            self.db.execute("INSERT INTO candles VALUES ('TEST0USDT','5m',?,90,92,89,91,103,9373)",(self.now,))
        after = self.now+300_000
        actual = engine.technical(self.db,"TEST0USDT","5m",after,96)
        expected = candle_window(self.db,"TEST0USDT","5m",after-96*300_000,after)
        self.assertEqual(engine.series_appends,1)
        keys = [col for col in expected.columns if col not in CANDLE_COLUMNS]
        pd.testing.assert_series_equal(actual[keys].iloc[-1],expected[keys].iloc[-1],check_exact=False)

    def test_precision_snapshot_preaggregation_matches_raw_join(self):
        start = self.now - 40*300_000
        with self.db:
            for index in range(8):
                stamp = self.now - 600_000 + index*60_000
                self.db.execute("INSERT INTO books VALUES ('TEST0USDT',?,'[]','[]',?,5)",(stamp,index+1))
                self.db.execute("""INSERT INTO tickers
                    (symbol,timestamp,open_interest,funding_rate) VALUES ('TEST0USDT',?,?,?)""",
                    (stamp,index+20,index*.01))
        frame = candle_window(self.db,"TEST0USDT","5m",start,self.now)
        raw = market_observations(self.db,frame,"TEST0USDT","5m",start,self.now)
        compact = market_observations(self.db,frame,"TEST0USDT","5m",start,self.now,compact=True)
        pd.testing.assert_frame_equal(raw,compact)

    def test_horizon_position_ignores_opposite_forecast_until_horizon(self):
        initialize(self.db,{},self.now-1000)
        buy = dict(symbol="TEST4USDT",timestamp=self.now,price=100,bid=99.99,ask=100.01,available_ms=self.now,
                   turnover=10_000_000,direction="LONG",spread_bps=2,strategy="aura_ml",reason="signal",hold_minutes=30)
        cycle(self.db,[buy],self.now)
        flip = dict(buy,direction="SHORT",timestamp=self.now+300_000,available_ms=self.now+300_000)
        cycle(self.db,[flip],self.now+300_000)
        self.assertIn("TEST4USDT",report(self.db)["positions"])
        late = dict(buy,direction="WAIT",timestamp=self.now+31*60_000)
        cycle(self.db,[late],self.now+31*60_000)
        self.assertEqual(report(self.db)["journal"][0]["reason"],"timeout")

    def test_management_direction_closes_existing_position_only(self):
        initialize(self.db,{},self.now-1000)
        buy = dict(symbol="TEST3USDT",timestamp=self.now,price=100,bid=99.99,ask=100.01,available_ms=self.now,
                   turnover=10_000_000,direction="LONG",spread_bps=2,strategy="momentum",reason="signal")
        cycle(self.db,[buy],self.now)
        watch = dict(buy,direction="WAIT",management_direction="SHORT",timestamp=self.now+5000)
        cycle(self.db,[watch],self.now+5000,missing_quote_fallback=False)
        self.assertFalse(report(self.db)["positions"])
        self.assertEqual(report(self.db)["journal"][0]["reason"],"signal")
