import socket
import tempfile
import time
import unittest
from pathlib import Path
from threading import Thread

import numpy as np
import pandas as pd
import requests
import uvicorn

from backend.quant.backtest import Portfolio, Settings, run
from backend.quant.dashboard import create_app
from backend.quant.models import (arima_forecast, direction_study, filtered_hmm_states, fit_hmm,
                                  fit_ou, garch_volatility, kalman_trend, monte_carlo)
from backend.quant.paper import cycle, initialize, report, reset
from backend.quant.research import compare, universe_eligibility
from backend.quant.storage import connect, save_universe
from backend.quant.strategies import RULES, STRATEGIES


def bars():
    return pd.DataFrame({
        "timestamp": [0, 60_000, 120_000], "available_ms": [60_000, 120_000, 180_000],
        "open": [100, 110, 110], "high": [101, 111, 111], "low": [99, 109, 109],
        "close": [100, 110, 110], "quote_volume": [1_000_000] * 3, "log_return": [0, .1, 0],
    })


class PortfolioTests(unittest.TestCase):
    def test_next_open_funding_and_shared_exposure(self):
        frames = {"A": bars(), "B": bars()}
        signals = {symbol: pd.Series([1, 0, 0]) for symbol in frames}
        cfg = Settings(max_positions=1, maker_fee=0, taker_fee=0, slippage=0)
        summary, trades = run(frames, signals, cfg, funding=[(120_000, "A", .001)])
        self.assertEqual(summary["trades"], 1)
        self.assertEqual(trades[0]["entry"], 110)
        self.assertEqual(trades[0]["opened"], 60_000)
        self.assertAlmostEqual(trades[0]["funding"], -2)
        self.assertAlmostEqual(summary["ending_equity"], 9998)

    def test_limit_uses_maker_fee_and_stop_precedes_take(self):
        frame = bars()
        frame.loc[1, ["open", "high", "low"]] = [100, 115, 90]
        cfg = Settings(order_type="limit", limit_offset=0, slippage=0, maker_fee=.001, taker_fee=.002, stop=.015)
        _, trades = run({"A": frame}, {"A": pd.Series([1, 0, 0])}, cfg)
        self.assertEqual(trades[0]["reason"], "stop")
        self.assertAlmostEqual(trades[0]["fees"], 2 + 20 * 98.5 * .002)

    def test_pair_does_not_open_single_leg(self):
        cfg = Settings(max_positions=1)
        _, trades = run({"A": bars(), "B": bars()}, {"A": pd.Series([1, 0, 0]), "B": pd.Series([-1, 0, 0])},
                        cfg, strategy="pair")
        self.assertEqual(trades, [])

    def test_neutral_signal_holds_unless_configured(self):
        free = dict(maker_fee=0, taker_fee=0, slippage=0)
        _, held = run({"A": bars()}, {"A": pd.Series([1, 0, 0])}, Settings(**free))
        self.assertEqual(held[0]["reason"], "end")
        _, exited = run({"A": bars()}, {"A": pd.Series([1, 0, 0])}, Settings(exit_on_neutral=True, **free))
        self.assertEqual(exited[0]["reason"], "signal")
        _, reversed_ = run({"A": bars()}, {"A": pd.Series([1, -1, float("nan")])}, Settings(**free))
        self.assertEqual(reversed_[0]["reason"], "signal")

    def test_zero_daily_loss_disables_lock(self):
        account = Portfolio(10_000)
        account.begin(0)
        account.cash = 5_000
        self.assertFalse(account.check_daily_limit(Settings(max_daily_loss=0)))
        self.assertTrue(account.check_daily_limit(Settings(max_daily_loss=.03)))
        account.daily_locked = True
        self.assertFalse(account.check_daily_limit(Settings()))
        with self.assertRaises(ValueError):
            Settings(max_daily_loss=-.01)

    def test_position_hold_minutes_overrides_settings(self):
        cfg = Settings(hold_minutes=240, maker_fee=0, taker_fee=0, slippage=0)
        account = Portfolio(cfg.capital)
        account.enter("A", 1, 100, 1e9, 0, cfg, "aura_ml", hold_minutes=30)
        self.assertEqual(account.positions["A"].hold_minutes, 30)
        frame = bars()
        _, kept = run({"A": frame}, {"A": pd.Series([1, -1, float("nan")])}, cfg)
        self.assertEqual(kept[0]["reason"], "signal")  # rule positions still exit on the opposite signal

    def test_size_scale_changes_entry_notional(self):
        cfg = Settings(maker_fee=0, taker_fee=0, slippage=0)
        small, large = Portfolio(cfg.capital), Portfolio(cfg.capital)
        small.enter("A", 1, 100, 1e9, 0, cfg, "aura_ml", size_scale=0.5)
        large.enter("A", 1, 100, 1e9, 0, cfg, "aura_ml", size_scale=5)  # clipped to 2x
        self.assertAlmostEqual(small.positions["A"].qty * 4, large.positions["A"].qty)

    def test_cooldown_blocks_reentry_after_close(self):
        cfg = Settings(cooldown_minutes=30)
        account = Portfolio(cfg.capital)
        self.assertEqual(account.enter("A", 1, 100, 1e9, 0, cfg, "x"), "opened")
        account.close("A", 100, 60_000, "stop", cfg)
        self.assertEqual(account.enter("A", 1, 100, 1e9, 60_000 + 29 * 60_000, cfg, "x"), "cooldown")
        self.assertEqual(account.enter("A", 1, 100, 1e9, 60_000 + 30 * 60_000, cfg, "x"), "opened")

    def test_trend_pullback_needs_trend_and_pullback(self):
        n = 400
        close = pd.Series(np.linspace(100, 140, n))
        close.iloc[-2] -= 2  # one pullback candle against the uptrend
        frame = pd.DataFrame({"close": close, "open": close - .05})
        frame["ema20"] = frame.close.ewm(span=20, adjust=False, min_periods=20).mean()
        mean, std = frame.close.rolling(20).mean(), frame.close.rolling(20).std()
        frame["price_z20"] = (frame.close - mean) / std
        signal = RULES["trend_pullback"](frame)
        self.assertTrue(signal.iloc[:199].isna().all())
        self.assertEqual(signal.iloc[-2], 1)
        self.assertFalse((signal == -1).any())


class SystemTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "quant.db"
        self.db = self.enterContext(connect(self.path))

    def test_universe_and_all_strategy_dispatch(self):
        save_universe(self.db, [{"symbol": "A", "symbolStatus": "normal"}, {"symbol": "B", "symbolStatus": "normal"}], 100)
        self.assertFalse(universe_eligibility(self.db)("A", 99))
        self.assertTrue(universe_eligibility(self.db)("A", 100))
        with self.db:
            for symbol, spread in (("A", 0), ("B", 2)):
                for i in range(150):
                    price = 100 + i / 8 + np.sin(i / 3) + spread
                    self.db.execute("INSERT INTO candles VALUES (?,?,?,?,?,?,?,?,?)",
                                    (symbol, "1m", i * 60_000, price, price + 1, price - 1, price, 100, price * 100))
        result = compare(self.db, ["A", "B"], "1m", 0, 150 * 60_000, STRATEGIES, Settings(),
                         evaluation_start=100 * 60_000)
        self.assertEqual(set(result["strategies"]), set(STRATEGIES))
        self.assertTrue(all(t["opened"] >= 100 * 60_000 for strategy in result["strategies"].values()
                            for t in strategy["trades"]))

    def test_paper_settings_restart_emergency_and_idempotence(self):
        initialize(self.db, {}, 1)
        row = dict(symbol="A", timestamp=60_001, price=100, bid=99.99, ask=100.01,
                   available_ms=60_000, turnover=10_000_000, direction="LONG",
                   spread_bps=2, strategy="momentum", reason="momentum entry conditions met")
        self.assertEqual(cycle(self.db, [row], 60_001), {"A": "opened"})
        with connect(self.path) as restarted:
            self.assertIn("A", report(restarted)["positions"])
            cycle(restarted, [row], 60_002, stop=True)
            cycle(restarted, [row], 60_003)
            saved = report(restarted)
        self.assertTrue(saved["halted"])
        self.assertFalse(saved["positions"])
        self.assertEqual(len(saved["journal"]), 1)
        self.assertEqual(saved["journal"][0]["reason"], "emergency")
        self.assertAlmostEqual(saved["net_pnl"], saved["realized_pnl"])
        self.assertEqual(saved["unrealized_pnl"], 0)

    def test_reset_archives_account_and_refuses_open_positions(self):
        initialize(self.db, {}, 1_000)
        with self.db:
            self.db.execute("INSERT INTO quant_paper_trades (symbol,strategy,closed_ms,pnl,trade) VALUES "
                            "('A','momentum',2000,-5,'{}')")
        account_id, cfg = reset(self.db, 3_000)
        self.assertEqual(cfg.stop, Settings().stop)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quant_paper_trades").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT trades,realized_pnl FROM quant_paper_accounts WHERE account_id=?",
                                         (account_id,)).fetchone(), (1, -5))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quant_paper_trades_archive").fetchone()[0], 1)
        self.assertAlmostEqual(report(self.db)["equity"], cfg.capital)
        buy = dict(symbol="A", timestamp=4_000, price=100, bid=99.99, ask=100.01, available_ms=4_000,
                   turnover=10_000_000, direction="LONG", spread_bps=2, strategy="momentum", reason="signal")
        cycle(self.db, [buy], 4_000)
        with self.assertRaises(ValueError):
            reset(self.db, 5_000)

    def test_dashboard_http_and_control(self):
        app = create_app(self.path, strategy="momentum", paper_settings={})
        with socket.socket() as listener, requests.Session() as client:
            listener.bind(("127.0.0.1", 0))
            base = f"http://127.0.0.1:{listener.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            worker.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(.02)
                self.assertTrue(server.started)
                html = client.get(base + "/", timeout=3).text
                self.assertIn("QUANT TERMINAL", html)
                self.assertIn("시장 스캐너", html)
                self.assertIn("누적 모의투자 수익률", html)
                scanner = client.get(base + "/scanner", timeout=3).json()
                self.assertIn("rows", scanner)
                self.assertIn("ROC", scanner["formula"])
                self.assertEqual(scanner["timeframe"], "5m")
                self.assertEqual(scanner["websocket"], "unreported")
                self.assertTrue(client.get(base + "/terminal.css", timeout=3).ok)
                self.assertTrue(client.get(base + "/terminal.js", timeout=3).ok)
                self.assertEqual(client.get(base + "/terminal/instrument?symbol=ETHUSDT&frame=1m", timeout=3).json()["predictions"], [])
                self.assertTrue(client.get(base + "/terminal/data", timeout=3).json()["tables"])
                page = client.get(base + "/paper/journal?page=0&size=10", timeout=3).json()
                self.assertEqual((page["total"], page["trades"], page["size"]), (0, [], 10))
                self.assertEqual(client.get(base + "/paper/journal?size=500", timeout=3).status_code, 422)
                self.assertEqual(client.get(base + "/paper/journal?outcome=win", timeout=3).json()["counts"], {"all": 0, "win": 0, "loss": 0})
                self.assertEqual(client.get(base + "/paper/journal?outcome=bad", timeout=3).status_code, 422)
                self.assertEqual(client.post(base + "/paper/halt", timeout=3).status_code, 403)
                stopped = client.post(base + "/paper/halt", headers={"X-Quant-Action": "paper-control"}, timeout=3)
                self.assertTrue(stopped.json()["halted"])
                self.assertTrue(client.get(base + "/paper", timeout=3).json()["halted"])
            finally:
                server.should_exit = True
                worker.join(5)


class ModelTests(unittest.TestCase):
    def test_models_with_seeded_series(self):
        rng = np.random.default_rng(49)
        error = rng.normal(size=300) / 100
        series = np.zeros(len(error))
        for i in range(1, len(error)):
            series[i] = .7 * series[i - 1] + error[i]
        self.assertGreater(fit_ou(series)["speed"], 0)
        self.assertEqual(len(arima_forecast(series, order=(1, 0, 0))), 1)
        self.assertGreater(garch_volatility(error)[0], 0)
        states = filtered_hmm_states(fit_hmm(error), error)
        np.testing.assert_allclose(states.sum(axis=1), 1)
        self.assertEqual(len(kalman_trend(series)), 300)
        self.assertEqual(monte_carlo(error, steps=5, paths=4).shape, (4, 5))

    def test_probability_validation_and_causality(self):
        n = 600
        signs = np.random.default_rng(27).choice([-1, 1], n)
        frame = pd.DataFrame({
            "timestamp": np.arange(n), "available_ms": np.arange(n) + 1, "open": 100,
            "close": 100 + np.r_[1, signs[:-1]], "log_return": signs, "roc12": signs,
            "rsi14": signs, "rvol20": signs, "price_z20": signs, "volume_z20": signs,
        })
        result, _ = direction_study(frame, train_size=100, test_size=30)
        self.assertTrue(result.p_up.iloc[:160].isna().all())
        self.assertTrue(result.p_up.iloc[-1] > .5 if signs[-1] > 0 else result.p_up.iloc[-1] < .5)
        mutated = frame.copy()
        mutated.loc[400:, "close"] = 100
        changed, _ = direction_study(mutated, train_size=100, test_size=30)
        pd.testing.assert_frame_equal(result.iloc[:399], changed.iloc[:399])
